"""Ukrainian stdio MCP layer over the existing ``sources`` dictionary server.

Exposes only the tools and parameters declared in a ``--tools FILE`` JSON table,
using KMU-2010 transliterated wire names (ASCII-safe for both Codex and Gemini),
Ukrainian descriptions and Cyrillic parameter names, and table-driven Ukrainian
label replacement in answers. Dictionary texts, quotations, URLs, and numbers
are preserved verbatim.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import selectors
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TextIO

from lu_machinery.agent_runtime.review_mcp import (
    REVIEWER_SOURCES_ENV,
    review_server_checkout,
    sources_server_args,
    sources_server_launch,
)
from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.common import json_depth

_JSON_MAX_DEPTH = 512  # not-a-parameter: bounded JSON parser depth
_WIRE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MAX_GEMINI_QUALIFIED_TOOL_LEN = 64  # not-a-parameter: Gemini ^[a-zA-Z0-9_-]{1,64}$ limit
_UPSTREAM_CLOSE_TIMEOUT_S = 2.0  # not-a-parameter: child stdio server shutdown bound
_DEFAULT_PROTOCOL_VERSION = "2024-11-05"
_SERVER_VERSION = "1.0"
_RECORD_ENV = "LU_SOURCES_LAYER_RECORD"
_NAME_MODES: frozenset[str] = frozenset({"cyrillic", "latin"})

# Official Ukrainian transliteration of 2010 (KMU Resolution No. 55 of 27.01.2010).
_UK_WORD_INTERNAL_CHARS = frozenset(
    "абвгґдеєжзиіїйклмнопрстуфхцчшщьюяАБВГҐДЕЄЖЗИІЇЙКЛМНОПРСТУФХЦЧШЩЬЮЯ'’ʼ"
)
_UK_WORD_START_MAP: dict[str, str] = {"є": "ye", "ї": "yi", "й": "y", "ю": "yu", "я": "ya"}
_UK_NON_START_MAP: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l",
    "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "",
    "ю": "iu", "я": "ia",
}
_APOSTROPHES = frozenset("'’ʼ")

_NEVER_DROP_FIELDS: frozenset[str] = frozenset(
    {"error", "errors", "error_code", "isError", "status", "state", "disposition"}
)
_NEVER_DROP_CF: frozenset[str] = frozenset(k.casefold() for k in _NEVER_DROP_FIELDS)
_TABLE_HEADING_FIELDS: frozenset[str] = frozenset(
    {"lemma", "Lemma", "pos", "POS", "tags", "required_tags", "grammatical_tags", "status", "state"}
)
_TAG_LIST_FIELDS: frozenset[str] = frozenset({"required_tags", "grammatical_tags"})
_LABEL_EXACT_FIELDS: frozenset[str] = frozenset(
    {
        "pos", "status", "disposition", "state", "error_code", "reason", "ranking",
        "source_role", "explanation_language", "detail", "subject", "classification",
        "source_family", "error_type", "check", "receipt_outcome", "official_relation",
        "stress_source", "reading_origin", "pedagogical_source", "kind", "collection",
        "result",
    }
)
_LABEL_LIST_FIELDS: frozenset[str] = frozenset({"evidence_tags", "checks"})
_LABEL_MESSAGE_FIELDS: frozenset[str] = frozenset(
    {"message", "note", "warning", "hint", "detail_note", "notice", "dictionary"}
)
_PROSE_BODY_FIELDS: frozenset[str] = frozenset(
    {
        "text", "full_text", "definition", "etymology", "explanation", "russian explanation",
        "russian explanation (do not quote as meaning)", "quote", "quotation", "article",
        "passage", "content", "context", "example", "examples", "gloss", "meaning",
    }
)
_PROSE_PRE_BODY_HEADERS: frozenset[str] = frozenset(
    {"record", "url", "source", "locator", "other matches", "section"}
)
_PROSE_INLINE_LABEL_FIELDS: frozenset[str] = frozenset(
    {
        "pos", "tags", "tag_gloss", "is_archaic", "status", "state", "disposition",
        "has_archaic_forms", "type", "error_type", "source family", "explanation language",
        "classification", "authentic ukrainian", "russianism/calque warning",
        "evidence tags", "sovietization risk", "subject", "notice",
    }
)
_JSON_PROTECTED_CONTENT_FIELDS: frozenset[str] = frozenset(
    {
        "text", "full_text", "definition", "etymology", "etymology_text", "article_text",
        "explanation", "quote", "quotation", "article", "passage", "content", "context",
        "example", "examples", "gloss", "meaning", "line", "excerpt_full", "citations",
        "terms", "sense_gloss", "url", "official_url", "raw_response_ref",
        "content_sha256", "response_sha256", "file_sha256", "retrieved_at",
        "started_at", "finished_at",
    }
)
_SCHEMA_STRUCTURAL_KEYS: tuple[str, ...] = (
    "type", "default", "enum", "minimum", "maximum", "minLength",
    "maxLength", "minItems", "maxItems", "uniqueItems", "pattern",
)

_HEADING_RE = re.compile(r"^(#{1,6}\s+)(.+)$")
_FIELD_LINE_RE = re.compile(r"^((?:-\s+)?)\*\*([^*]+)\*\*:(.*)$")
_PLAIN_FIELD_LINE_RE = re.compile(r"^((?:-\s+)?)([^:*\n]+?):(.*)$")
_BOLD_HEADING_RE = re.compile(r"^(\*\*)([^*]+)(\*\*)(.*)$")
_PIPE_FIELD_RE = re.compile(r"^\*\*([^*]+)\*\*:\s*(.*)$")
# Letters are escaped because the Semgrep regex-dos rule cannot read a literal Cyrillic letter in a class.
_CYRILLIC_RE = re.compile(r"[\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490]")
_URL_RE = re.compile(r"https?://\S+")
_PIPE_SEP = "  |  "
# Linear: the separator is not in the repeated class, so no text matches two ways (200k chars: <40 ms).
# nosemgrep: python.lang.security.audit.regex_dos
_VESUM_BACKTICK_RE = re.compile(r"^`([a-z0-9_]+(?::[a-z0-9_]+)*)`$")
_PROTECTED_SPAN_RE = re.compile(
    r"https?://\S+|`[^`\n]+`|\u00ab[^\u00bb\n]+\u00bb|\"[^\"\n]+\""
    r"|(?<![\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490A-Za-z])'[^'\n]+'(?![\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490A-Za-z])"
)
_HEX_DIGEST_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_PCT_ESCAPE_RE = re.compile(r"%[0-9a-fA-F]{2}")
# Linear: the separator is not in the repeated class, so no text matches two ways (200k chars: <40 ms).
# nosemgrep: python.lang.security.audit.regex_dos
_LATIN_WORD_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+(?:[_'-][A-Za-z]+)*(?:[0-9]+)?(?![A-Za-z0-9])")
# The names our dictionary server gives the forbidden dictionary: "11 томах", "СУМ-11" and "sum11"
# with any joining sign, and its page address on slovnyk.me.
_SUM11_RE = re.compile(
    r"(?<!\d)11(?:-\u0442\u0438)?\s+\u0442\u043e\u043c\u0430\u0445"
    r"|(?<![^\W_])(?:\u0441\u0443\u043c|sum)(?:_|[^\w.,;:!?()\n]){0,3}11(?!\d)"
    r"|/sum(?![\w-])",
    re.IGNORECASE,
)
_SUM11_SLUGS: frozenset[str] = frozenset({"sum", "сум"})  # a dictionary only in the fields below; elsewhere a word
_SOURCE_FIELDS: frozenset[str] = frozenset({"dict", "dictionary", "dictionaries", "dictionary_slug", "dictionary_label", "source", "source_id", "collection"})
_WITHHELD_TEXT = "Відповідь вилучено: вона посилається на закритий словник. Робити з цього висновки про слово не можна."
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")
_INLINE_HEADWORD_ENTRY_RE = re.compile(r"(?:^|(?<=\s))([\u0410-\u042f\u0430-\u044f\u0456\u0457\u0454\u0491\u0406\u0407\u0404\u0490'\u2019\u02bc-]+)\s+\u2014\s+")


def _apply_case(latin: str, *, upper: bool, all_caps: bool) -> str:
    if not upper or not latin:
        return latin
    return latin.upper() if all_caps else latin[0].upper() + latin[1:]


def transliterate_uk_2010(text: str) -> str:
    """Transliterate Ukrainian Cyrillic to Latin per KMU Resolution No. 55 (2010)."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        lower = ch.lower()
        if ch in _APOSTROPHES:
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
        if lower == "з" and i + 1 < n and text[i + 1].lower() == "г":
            u1, u2 = ch.isupper(), text[i + 1].isupper()
            out.append("ZGH" if (u1 and u2) else ("Zgh" if u1 else "zgh"))
            i += 2
            continue
        at_start = i == 0 or text[i - 1] not in _UK_WORD_INTERNAL_CHARS
        mapped = _UK_WORD_START_MAP[lower] if (at_start and lower in _UK_WORD_START_MAP) else _UK_NON_START_MAP[lower]
        upper = ch.isupper()
        adj_upper = (i + 1 < n and text[i + 1].isalpha() and text[i + 1].isupper()) or (
            i > 0 and text[i - 1].isalpha() and text[i - 1].isupper()
        )
        out.append(_apply_case(mapped, upper=upper, all_caps=upper and adj_upper))
        i += 1
    return "".join(out)


def wire_name(name: str) -> str:
    """Convert a Ukrainian or ASCII identifier to a wire-safe MCP tool/server name."""
    raw = name.strip()
    if not raw:
        raise ValueError("tool or server name must be non-empty")
    normalized = re.sub(r"\s+", "_", transliterate_uk_2010(raw))
    if not _WIRE_NAME_RE.fullmatch(normalized):
        raise ValueError(f"name {name!r} transliterates to {normalized!r}, which violates ^[A-Za-z0-9_-]+$")
    return normalized


def _translate_value_str(text: str, mapping: Mapping[str, str]) -> str:
    """Translate a single value or comma-separated values via *mapping*, preserving spacing."""
    if text in mapping:
        return mapping[text]
    if "," not in text:
        return text
    translated: list[str] = []
    changed = False
    for part in text.split(","):
        mapped = mapping.get(part.strip())
        if mapped is not None:
            changed = True
            lead = part[: len(part) - len(part.lstrip())]
            trail = part[len(part.rstrip()) :]
            translated.append(f"{lead}{mapped}{trail}")
        else:
            translated.append(part)
    return ",".join(translated) if changed else text


def _translate_param_value(value: Any, mapping: Mapping[str, str]) -> Any:
    if not mapping:
        return value
    if isinstance(value, str):
        return _translate_value_str(value, mapping)
    if isinstance(value, list):
        return [_translate_value_str(item, mapping) if isinstance(item, str) else item for item in value]
    return value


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
        return _translate_param_value(value, self.values)

    def translate_outbound(self, value: Any) -> Any:
        return _translate_param_value(value, self.old_to_new_values)


@dataclass(frozen=True)
class ToolSpec:
    """Mapping for one exposed tool."""

    old_name: str
    display_name: str
    wire_name: str
    description: str
    parameters: tuple[ParameterSpec, ...]
    labels: Mapping[str, str]
    drop: frozenset[str] = field(default_factory=frozenset)
    cut_from: tuple[str, ...] = ()
    table_labels: Mapping[str, str] = field(default_factory=dict)
    tool_labels: Mapping[str, str] = field(default_factory=dict)
    shared_labels: Mapping[str, str] = field(default_factory=dict)
    table_param_old_to_new_values: Mapping[str, str] = field(default_factory=dict)
    param_old_to_new: Mapping[str, str] = field(init=False)
    param_new_to_old: Mapping[str, str] = field(init=False)
    param_by_old: Mapping[str, ParameterSpec] = field(init=False)
    param_by_new: Mapping[str, ParameterSpec] = field(init=False)
    param_old_to_new_values: Mapping[str, str] = field(init=False)
    effective_param_values: Mapping[str, str] = field(init=False)

    def __post_init__(self) -> None:
        if not self.table_labels:
            object.__setattr__(self, "table_labels", dict(self.labels))
        object.__setattr__(self, "param_old_to_new", {p.old_name: p.new_name for p in self.parameters})
        object.__setattr__(self, "param_new_to_old", {p.new_name: p.old_name for p in self.parameters})
        object.__setattr__(self, "param_by_old", {p.old_name: p for p in self.parameters})
        object.__setattr__(self, "param_by_new", {p.new_name: p for p in self.parameters})
        own_vals: dict[str, str] = {}
        for p in self.parameters:
            for old_v, uk_v in p.old_to_new_values.items():
                own_vals.setdefault(old_v, uk_v)
        object.__setattr__(self, "param_old_to_new_values", own_vals)
        eff = dict(self.table_param_old_to_new_values)
        eff.update(own_vals)
        object.__setattr__(self, "effective_param_values", eff)

    def exposed_name(self, names: str = "latin") -> str:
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
    shared_drop: frozenset[str] = field(default_factory=frozenset)
    all_labels: Mapping[str, str] = field(default_factory=dict)
    by_wire_name: Mapping[str, ToolSpec] = field(init=False)
    by_display_name: Mapping[str, ToolSpec] = field(init=False)
    by_old_name: Mapping[str, ToolSpec] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "by_wire_name", {t.wire_name: t for t in self.tools})
        object.__setattr__(self, "by_display_name", {t.display_name: t for t in self.tools})
        object.__setattr__(self, "by_old_name", {t.old_name: t for t in self.tools})

    def tool_by_exposed_name(self, name: str, names: str = "latin") -> ToolSpec | None:
        if names == "cyrillic":
            return self.by_display_name.get(name)
        if names == "latin":
            return self.by_wire_name.get(name)
        raise ValueError(f"unsupported names mode: {names!r}")


def _validate_drop(raw: object, context: str) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or any(not isinstance(x, str) or not x.strip() for x in raw):
        raise ValueError(f"{context} must be a JSON list of non-empty field name strings")
    return frozenset(raw)


def _validate_cut_from(raw: object, context: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(x, str) or not x.strip() for x in raw):
        raise ValueError(f"{context} must be a JSON list of non-empty marker strings")
    return tuple(raw)


def _validate_labels(raw: object, context: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{context} must be a JSON object of old_label -> uk_label pairs")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k or not isinstance(v, str):
            raise ValueError(f"{context} entries must map non-empty string keys to string values")
        if k.strip().isdigit() and len(k.strip()) > 1:
            raise ValueError(f"{context} must not map bare numbers ({k!r})")
        result[k] = v
    return result


def _req_str(mapping: Mapping[str, Any], key: str, ctx: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{ctx}.{key} must be a non-empty string")
    return val


def parse_tools_table(data: object) -> ToolsTable:
    """Validate and compile a parsed JSON object into a :class:`ToolsTable`."""
    if not isinstance(data, dict):
        raise ValueError("tools file must contain a JSON object")
    raw_server = _req_str(data, "server", "tools file")
    server_wire = wire_name(raw_server)
    shared_labels = _validate_labels(data.get("labels"), "top-level 'labels'")
    shared_drop = _validate_drop(data.get("drop"), "top-level 'drop'")
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        raise ValueError("tools file must define a non-empty list 'tools'")

    table_fallback_labels: dict[str, str] = {}
    table_param_old_to_new: dict[str, str] = {}
    for idx, entry in enumerate(raw_tools):
        if not isinstance(entry, dict):
            continue
        if entry.get("labels") is not None:
            for k, v in _validate_labels(entry.get("labels"), f"tools[{idx}].labels").items():
                table_fallback_labels.setdefault(k, v)
        if isinstance(entry.get("parameters"), dict):
            for p_val in entry["parameters"].values():
                if isinstance(p_val, dict) and isinstance(p_val.get("values"), dict):
                    for uk_v, old_v in p_val["values"].items():
                        if isinstance(uk_v, str) and uk_v and isinstance(old_v, str) and old_v:
                            table_param_old_to_new.setdefault(old_v, uk_v)
    table_fallback_labels.update(shared_labels)

    seen_old: set[str] = set()
    seen_wire: set[str] = set()
    specs: list[ToolSpec] = []
    for idx, entry in enumerate(raw_tools):
        ctx = f"tools[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{ctx} must be an object")
        old_name = _req_str(entry, "old_name", ctx)
        new_name = _req_str(entry, "new_name", ctx)
        description = _req_str(entry, "description", ctx)
        if old_name in seen_old:
            raise ValueError(f"duplicate old_name {old_name!r}")
        seen_old.add(old_name)
        tool_wire = wire_name(new_name)
        if tool_wire in seen_wire:
            raise ValueError(f"duplicate wire tool name {tool_wire!r} (from {new_name!r})")
        seen_wire.add(tool_wire)
        qlen = len(f"mcp_{server_wire}_{tool_wire}")
        if qlen > _MAX_GEMINI_QUALIFIED_TOOL_LEN:
            raise ValueError(
                f"qualified tool name mcp_{server_wire}_{tool_wire} exceeds {_MAX_GEMINI_QUALIFIED_TOOL_LEN} characters ({qlen})"
            )
        raw_params = entry.get("parameters")
        if not isinstance(raw_params, dict):
            raise ValueError(f"{ctx}.parameters must be an object")
        param_specs: list[ParameterSpec] = []
        seen_param_new: set[str] = set()
        for p_old, p_val in raw_params.items():
            if not isinstance(p_old, str) or not p_old.strip() or not isinstance(p_val, dict):
                raise ValueError(f"{ctx}.parameters[{p_old!r}] must be an object with a non-empty key")
            p_desc = _req_str(p_val, "description", f"{ctx}.parameters[{p_old!r}]")
            p_new = p_val.get("new_name", p_old)
            if not isinstance(p_new, str) or not p_new.strip():
                raise ValueError(f"{ctx}.parameters[{p_old!r}].new_name must be a non-empty string")
            if p_new in seen_param_new:
                raise ValueError(f"{ctx}.parameters has duplicate new_name {p_new!r}")
            seen_param_new.add(p_new)
            raw_values = p_val.get("values")
            values_map: dict[str, str] = {}
            if raw_values is not None:
                if not isinstance(raw_values, dict) or any(
                    not isinstance(k, str) or not k or not isinstance(v, str) or not v for k, v in raw_values.items()
                ):
                    raise ValueError(f"{ctx}.parameters[{p_old!r}].values must map non-empty strings to non-empty strings")
                values_map = dict(raw_values)
            param_specs.append(ParameterSpec(old_name=p_old, new_name=p_new, description=p_desc, values=values_map))

        tool_labels = _validate_labels(entry.get("labels"), f"{ctx}.labels")
        tool_drop = _validate_drop(entry.get("drop"), f"{ctx}.drop")
        tool_cut_from = _validate_cut_from(entry.get("cut_from"), f"{ctx}.cut_from")
        merged_labels = {**shared_labels, **tool_labels}
        effective_table_labels = {**table_fallback_labels, **merged_labels}
        specs.append(
            ToolSpec(
                old_name=old_name,
                display_name=new_name.strip(),
                wire_name=tool_wire,
                description=description,
                parameters=tuple(param_specs),
                labels=merged_labels,
                drop=shared_drop | tool_drop,
                cut_from=tool_cut_from,
                table_labels=effective_table_labels,
                tool_labels=tool_labels,
                shared_labels=shared_labels,
                table_param_old_to_new_values=table_param_old_to_new,
            )
        )

    return ToolsTable(
        server_display_name=raw_server.strip(),
        server_wire_name=server_wire,
        shared_labels=shared_labels,
        tools=tuple(specs),
        shared_drop=shared_drop,
        all_labels=table_fallback_labels,
    )


def load_tools_table(path: Path | str, *, readers: Collection[str]) -> ToolsTable:
    """Read a tools table of either mode and refuse every tool the server does not declare read-only."""
    table = parse_tools_table(json_depth.loads(Path(path).read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH))
    if refused := sorted(set(table.by_old_name) - set(readers)):
        raise ValueError(f"tools table contains non-read-only or unknown sources tools: {refused!r}")
    return table


def extract_latin_words(value: Any) -> list[str]:
    """Return every remaining Latin word in a transformed answer (strings, dict keys, primitives)."""
    found: list[str] = []

    def _scan_str(text: str) -> None:
        cleaned = _HEX_DIGEST_RE.sub(" ", _PCT_ESCAPE_RE.sub(" ", text))
        found.extend(_LATIN_WORD_RE.findall(cleaned))

    def _walk(node: Any) -> None:
        if node is True:
            found.append("true")
        elif node is False:
            found.append("false")
        elif node is None:
            found.append("null")
        elif isinstance(node, str):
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
    """Return remaining Latin words in a tool result's text content and structured payload."""
    found: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                found.extend(extract_latin_words(item["text"]))
    if result.get("structuredContent") is not None:
        found.extend(extract_latin_words(result["structuredContent"]))
    return found


def _compile_boundary_pattern(mapping: Mapping[str, str], *, include_underscore: bool) -> re.Pattern[str] | None:
    keys = sorted((k for k in mapping if k and len(k.strip()) > 1 and not k.strip().isdigit()), key=len, reverse=True)
    if not keys:
        return None
    parts: list[str] = []
    base = "A-Za-z0-9_" if include_underscore else "A-Za-z0-9"
    for key in keys:
        chars = base if "-" in key else f"{base}-"
        is_word = (lambda c: c.isalnum() or c == "_") if include_underscore else str.isalnum
        prefix = f"(?<![{chars}])" if is_word(key[0]) else ""
        suffix = f"(?![{chars}])" if is_word(key[-1]) else ""
        parts.append(f"{prefix}{re.escape(key)}{suffix}")
    return re.compile("|".join(parts))


def _replace_outside_spans(
    text: str,
    mapping: Mapping[str, str],
    pattern: re.Pattern[str] | None,
    span_re: re.Pattern[str],
    *,
    exact_requires_multi: bool = False,
) -> str:
    if not text or not mapping or pattern is None:
        return text
    if text in mapping and (not exact_requires_multi or (len(text.strip()) > 1 and not text.strip().isdigit())):
        return mapping[text]
    if span_re is _URL_RE and _URL_RE.fullmatch(text.strip()):
        return text
    out: list[str] = []
    pos = 0
    for span in span_re.finditer(text):
        chunk = text[pos : span.start()]
        if chunk:
            out.append(pattern.sub(lambda m: mapping[m.group(0)], chunk))
        out.append(span.group(0))
        pos = span.end()
    if pos < len(text):
        out.append(pattern.sub(lambda m: mapping[m.group(0)], text[pos:]))
    return "".join(out)


def _replace_param_values_in_text(text: str, mapping: Mapping[str, str], pattern: re.Pattern[str] | None) -> str:
    return _replace_outside_spans(text, mapping, pattern, _URL_RE)


def _replace_labels_in_label_text(text: str, labels: Mapping[str, str], pattern: re.Pattern[str] | None) -> str:
    return _replace_outside_spans(text, labels, pattern, _PROTECTED_SPAN_RE, exact_requires_multi=True)


def _translate_json_primitive(
    node: bool | None,
    spec: ToolSpec,
    missing_labels: Counter[str] | None = None,
) -> Any:
    """Replace JSON true/false/null using tool labels then top-level labels; list if missing."""
    candidates: tuple[str, ...]
    if node is True:
        candidates, canonical = ("true", "True"), "true"
    elif node is False:
        candidates, canonical = ("false", "False"), "false"
    else:
        candidates, canonical = ("null", "None", "none"), "null"

    sources = (spec.tool_labels, spec.shared_labels) if (spec.tool_labels or spec.shared_labels) else (spec.labels,)
    for mapping in sources:
        for key in candidates:
            if key in mapping:
                return mapping[key]
    if missing_labels is not None:
        missing_labels[canonical] += 1
    return node


def _is_status_or_state_field(field_name: str) -> bool:
    return field_name in {"status", "state", "disposition"} or field_name.endswith(("_status", "_state"))


def _build_drop_matchers(drop: frozenset[str]) -> tuple[frozenset[str], dict[str, str], dict[str, str]]:
    effective = frozenset(
        item
        for item in drop
        if item not in _NEVER_DROP_FIELDS
        and item.casefold() not in _NEVER_DROP_CF
        and not _is_status_or_state_field(item.casefold().replace(" ", "_"))
    )
    by_cf: dict[str, str] = {}
    by_snake: dict[str, str] = {}
    for item in sorted(effective):
        cf = item.casefold()
        by_cf.setdefault(cf, item)
        by_snake.setdefault(cf.replace(" ", "_"), item)
    return effective, by_cf, by_snake


def _match_drop_label(
    raw_key: str, effective: frozenset[str], by_cf: Mapping[str, str], by_snake: Mapping[str, str]
) -> str | None:
    stripped = raw_key.strip()
    if not effective or not stripped:
        return None
    if stripped in effective:
        return stripped
    cf = stripped.casefold()
    return by_cf.get(cf) or by_snake.get(cf.replace(" ", "_"))


def _replace_colon_tags(tag_text: str, labels: Mapping[str, str]) -> str:
    """Replace VESUM tags inside a colon-split tag line, matching compound tags first."""
    if ":" not in tag_text:
        return labels.get(tag_text, tag_text)
    tokens = tag_text.split(":")
    out: list[str] = []
    i, n = 0, len(tokens)
    while i < n:
        for j in range(n, i + 1, -1):
            compound = ":".join(tokens[i:j])
            if compound in labels:
                out.append(labels[compound])
                i = j
                break
        else:
            tok = tokens[i]
            out.append(tok if (tok == "pos" and "pron:pos" in labels) else labels.get(tok, tok))
            i += 1
    return ":".join(out)


def _replace_semicolon_gloss(gloss_text: str, labels: Mapping[str, str], pattern: re.Pattern[str] | None = None) -> str:
    return "; ".join(
        labels[p] if p in labels else (_replace_labels_in_label_text(p, labels, pattern) if pattern else p)
        for p in gloss_text.split("; ")
    )


def _replace_backtick_tags(val: str, labels: Mapping[str, str]) -> str:
    m_bt = _VESUM_BACKTICK_RE.match(val.strip())
    return f"`{_replace_colon_tags(m_bt.group(1), labels)}`" if m_bt else _replace_colon_tags(val, labels)


def _replace_pipe_line(line: str, labels: Mapping[str, str], pattern: re.Pattern[str] | None) -> str:
    """Replace field names and VESUM tags on a pipe-separated analysis row."""
    leading, body = ("- ", line[2:]) if line.startswith("- ") else ("", line)
    new_segments: list[str] = []
    for seg in body.split(_PIPE_SEP):
        stripped = seg.strip()
        m_field = _PIPE_FIELD_RE.match(stripped)
        if m_field:
            key, val = m_field.group(1), m_field.group(2)
            key_cf = key.casefold()
            if key_cf == "tags":
                new_val = _replace_backtick_tags(val, labels)
            elif key_cf == "tag_gloss":
                new_val = _replace_semicolon_gloss(val, labels, pattern)
            elif key_cf in _PROSE_INLINE_LABEL_FIELDS:
                new_val = labels.get(val.strip(), val)
            else:
                new_val = val
            new_segments.append(f"**{labels.get(key, key)}**: {new_val}")
        elif m_bt := _VESUM_BACKTICK_RE.match(stripped):
            new_segments.append(f"`{_replace_colon_tags(m_bt.group(1), labels)}`")
        else:
            new_segments.append(seg)
    return leading + _PIPE_SEP.join(new_segments)


def transform_prose(
    text: str,
    labels: Mapping[str, str],
    *,
    is_error: bool = False,
    drop: frozenset[str] = frozenset(),
    dropped_counts: Counter[str] | None = None,
    param_values: Mapping[str, str] | None = None,
) -> str:
    """Replace table labels, drop ``label: value`` metadata lines, and restore parameter values in Markdown/prose answers."""
    if not text:
        return text
    pattern = _compile_boundary_pattern(labels, include_underscore=True) if labels else None
    param_map = param_values or {}
    param_pattern = _compile_boundary_pattern(param_map, include_underscore=False)
    effective_drop, drop_by_cf, drop_by_snake = _build_drop_matchers(drop)
    error_protected = frozenset({"message", "detail", "reason"}) if is_error else frozenset()
    if pattern is None and param_pattern is None and not effective_drop:
        return text
    if not is_error and text in labels:
        return labels[text]

    out: list[str] = []
    in_body = False
    saw_meta = False
    saw_blank_after_meta = False

    def _update_section_for_key(key_cf: str) -> None:
        nonlocal in_body, saw_meta, saw_blank_after_meta
        if key_cf in _PROSE_BODY_FIELDS or key_cf == "record":
            in_body, saw_meta, saw_blank_after_meta = True, False, False
        elif key_cf in _PROSE_PRE_BODY_HEADERS:
            in_body, saw_meta, saw_blank_after_meta = False, True, False

    for raw_line in text.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            line, eol = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            line, eol = raw_line[:-1], "\n"
        else:
            line, eol = raw_line, ""

        if not line.strip():
            if saw_meta:
                saw_blank_after_meta = True
            out.append(raw_line)
            continue

        if m_heading := _HEADING_RE.match(line):
            in_body = saw_meta = saw_blank_after_meta = False
            out.append(m_heading.group(1) + _replace_labels_in_label_text(m_heading.group(2), labels, pattern) + eol)
            continue

        if not in_body and _PIPE_SEP in line:
            out.append(_replace_pipe_line(line, labels, pattern) + eol)
            continue

        if m_field := _FIELD_LINE_RE.match(line):
            bullet, key, rest = m_field.groups()
            key_cf = key.casefold()
            matched_drop = (
                None if (in_body or key_cf in error_protected) else _match_drop_label(key, effective_drop, drop_by_cf, drop_by_snake)
            )
            if matched_drop is not None:
                _update_section_for_key(key_cf)
                if dropped_counts is not None:
                    dropped_counts[matched_drop] += 1
                continue

            new_key = labels.get(key, key)
            if key_cf in _PROSE_BODY_FIELDS:
                _update_section_for_key(key_cf)
                out.append(f"{bullet}**{new_key}**:{rest}{eol}")
                continue
            in_body = False
            _update_section_for_key(key_cf)

            if key_cf in _PROSE_INLINE_LABEL_FIELDS or key_cf == "source":
                val_s = rest.strip()
                lead_ws = rest[: len(rest) - len(rest.lstrip())] if val_s else rest
                if key_cf == "tags":
                    rval = _replace_backtick_tags(val_s, labels)
                elif key_cf == "tag_gloss":
                    rval = _replace_semicolon_gloss(val_s, labels, pattern)
                elif key_cf == "evidence tags":
                    rval = _translate_value_str(val_s, labels)
                elif key_cf in {"notice", "explanation language", "sovietization risk", "source"}:
                    rval = labels.get(val_s, _replace_labels_in_label_text(val_s, labels, pattern))
                else:
                    rval = labels.get(val_s, val_s)
                rval = _replace_param_values_in_text(rval, param_map, param_pattern)
                out.append(f"{bullet}**{new_key}**:{lead_ws}{rval}{eol}")
            elif key not in labels and key_cf not in _PROSE_PRE_BODY_HEADERS and _CYRILLIC_RE.search(key):
                rrest = _replace_param_values_in_text(_replace_labels_in_label_text(rest, labels, pattern), param_map, param_pattern)
                out.append(f"{bullet}**{new_key}**:{rrest}{eol}")
            elif key_cf == "url":
                out.append(f"{bullet}**{new_key}**:{rest}{eol}")
            else:
                out.append(f"{bullet}**{new_key}**:{_replace_param_values_in_text(rest, param_map, param_pattern)}{eol}")
            continue

        if not in_body and (m_bold := _BOLD_HEADING_RE.match(line)):
            in_body = saw_meta = saw_blank_after_meta = False
            o_mark, inner, c_mark, tail = m_bold.groups()
            out.append(
                f"{o_mark}{_replace_labels_in_label_text(inner, labels, pattern)}{c_mark}"
                f"{_replace_labels_in_label_text(tail, labels, pattern)}{eol}"
            )
            continue

        if saw_blank_after_meta:
            in_body = True
        if in_body:
            out.append(raw_line)
            continue

        if effective_drop and _PIPE_SEP not in line and (m_plain := _PLAIN_FIELD_LINE_RE.match(line)):
            pkey = m_plain.group(2).strip()
            pkey_cf = pkey.casefold()
            matched_drop = None if pkey_cf in error_protected else _match_drop_label(pkey, effective_drop, drop_by_cf, drop_by_snake)
            if matched_drop is not None:
                _update_section_for_key(pkey_cf)
                if dropped_counts is not None:
                    dropped_counts[matched_drop] += 1
                continue

        if is_error:
            out.append(raw_line)
        else:
            out.append(_replace_param_values_in_text(_replace_labels_in_label_text(line, labels, pattern), param_map, param_pattern) + eol)

    return "".join(out)


def _replace_tag_item(item: str, labels: Mapping[str, str]) -> str:
    if item in labels:
        return labels[item]
    if "=" in item:
        left, right = item.split("=", 1)
        return f"{left if left.isdigit() else labels.get(left, left)}={right if right.isdigit() else labels.get(right, right)}"
    return _replace_colon_tags(item, labels)


def _transform_tag_list(value: Any, labels: Mapping[str, str]) -> Any:
    if isinstance(value, list):
        return [_transform_tag_list(item, labels) for item in value]
    if isinstance(value, str):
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
    dropped_counts: Counter[str] | None = None,
    missing_labels: Counter[str] | None = None,
) -> Any:
    """Drop configured fields, replace JSON field names, primitives, and translated values without altering dictionary text."""
    labels = spec.labels
    table_labels = spec.table_labels or spec.labels
    pattern = _compile_boundary_pattern(labels, include_underscore=True)
    table_pattern = _compile_boundary_pattern(table_labels, include_underscore=True)
    param_values = spec.effective_param_values
    param_val_pattern = _compile_boundary_pattern(param_values, include_underscore=False)
    multiword_prefix_labels = tuple(sorted((k for k in labels if " " in k), key=len, reverse=True))
    effective_drop = spec.drop - _NEVER_DROP_FIELDS
    error_protected = frozenset({"message", "detail", "reason"}) if is_error else frozenset()

    def _walk(node: Any, *, field_name: str | None = None, under_query: bool = False, under_state_map: bool = False) -> Any:
        if isinstance(node, dict):
            is_ambig_stress = (
                spec.old_name == "verify_stress"
                and not is_error
                and node.get("disposition") == "ambiguous"
                and node.get("status") == "error"
            )
            has_kept = (bool(node.get("hits")) and "hits" not in effective_drop) or (
                bool(node.get("result")) and "result" not in effective_drop
            )
            drop_dup_summary = not is_error and "summary_prose" in node and has_kept
            result: dict[str, Any] = {}
            for raw_k, raw_v in node.items():
                if not isinstance(raw_k, str):
                    result[raw_k] = _walk(raw_v)
                    continue
                if raw_k == "summary_prose" and drop_dup_summary:
                    continue
                if raw_k in effective_drop and raw_k not in error_protected and not _is_status_or_state_field(raw_k):
                    if dropped_counts is not None:
                        dropped_counts[raw_k] += 1
                    continue
                if under_query:
                    new_k = spec.param_old_to_new.get(raw_k, labels.get(raw_k, raw_k))
                elif raw_k in _TABLE_HEADING_FIELDS or _is_status_or_state_field(raw_k):
                    new_k = labels.get(raw_k, table_labels.get(raw_k, raw_k))
                else:
                    new_k = labels.get(raw_k, raw_k)
                effective_v = "ambiguous" if (is_ambig_stress and raw_k == "status") else raw_v
                result[new_k] = _walk(
                    effective_v,
                    field_name=raw_k,
                    under_query=under_query or (raw_k == "query" and isinstance(raw_v, dict)),
                    under_state_map=_is_status_or_state_field(raw_k) and isinstance(raw_v, dict),
                )
            return result

        if isinstance(node, list):
            if field_name in _TAG_LIST_FIELDS:
                return _transform_tag_list(node, table_labels)
            if field_name in _LABEL_LIST_FIELDS:
                return [
                    table_labels.get(item, item) if isinstance(item, str) else _walk(item, field_name=field_name, under_query=under_query)
                    for item in node
                ]
            return [_walk(item, field_name=field_name, under_query=under_query) for item in node]

        if node is None or isinstance(node, bool):
            return _translate_json_primitive(node, spec, missing_labels)
        if not isinstance(node, str) or field_name is None:
            return node
        if under_query:
            if (pspec := spec.param_by_old.get(field_name)) is not None and (t := pspec.translate_outbound(node)) != node:
                return t
            if field_name in _LABEL_EXACT_FIELDS and (mapped := labels.get(node, table_labels.get(node))) is not None:
                return mapped
            return node if field_name in _JSON_PROTECTED_CONTENT_FIELDS else _replace_param_values_in_text(node, param_values, param_val_pattern)
        if under_state_map:
            return labels.get(node, table_labels.get(node, node))
        if field_name == "tool":
            return spec.exposed_name(names) if node == spec.old_name else labels.get(node, node)
        if field_name == "tags":
            return _replace_colon_tags(node, table_labels)
        if field_name == "tag_gloss":
            return _replace_semicolon_gloss(node, table_labels, table_pattern)
        if field_name in _TAG_LIST_FIELDS:
            return _transform_tag_list(node, table_labels)
        if field_name == "summary_prose":
            return transform_prose(
                node, table_labels, is_error=is_error, drop=spec.drop, dropped_counts=dropped_counts, param_values=param_values
            )
        if field_name in _LABEL_EXACT_FIELDS or _is_status_or_state_field(field_name):
            if is_error and field_name == "status" and node == "error":
                return node
            return labels.get(node, table_labels.get(node, node))
        if field_name == "source" and node in labels:
            return labels[node]
        if field_name in _LABEL_MESSAGE_FIELDS:
            if is_error:
                return node
            return _replace_param_values_in_text(_replace_labels_in_label_text(node, labels, pattern), param_values, param_val_pattern)
        if field_name in spec.param_by_old and (t := spec.param_by_old[field_name].translate_outbound(node)) != node:
            return t
        if field_name in _JSON_PROTECTED_CONTENT_FIELDS:
            if not is_error and field_name in {"definition", "text"} and multiword_prefix_labels:
                for pkey in multiword_prefix_labels:
                    if node == pkey:
                        return labels[pkey]
                    if node.startswith(pkey + " "):
                        return labels[pkey] + node[len(pkey) :]
            return node
        return _replace_param_values_in_text(node, param_values, param_val_pattern)

    return _walk(value, under_query=in_query)


def _transform_text_channel(
    text: str,
    spec: ToolSpec,
    *,
    is_error: bool,
    names: str = "latin",
    dropped_counts: Counter[str] | None = None,
    missing_labels: Counter[str] | None = None,
) -> str:
    if text.lstrip().startswith(("{", "[")):
        try:
            parsed = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            transformed = transform_json_value(
                parsed, spec, is_error=is_error, names=names, dropped_counts=dropped_counts, missing_labels=missing_labels
            )
            return json.dumps(transformed, ensure_ascii=False, indent=2)
    return transform_prose(
        text,
        spec.table_labels or spec.labels,
        is_error=is_error,
        drop=spec.drop,
        dropped_counts=dropped_counts,
        param_values=spec.effective_param_values,
    )


def _result_is_error(result: Mapping[str, Any]) -> bool:
    if result.get("isError") is True:
        return True
    sc = result.get("structuredContent")
    content = result.get("content")
    if sc is None and isinstance(content, list) and len(content) == 1:  # some lookups send their error only as JSON text
        try:
            sc = json_depth.loads(content[0]["text"], max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            return False
    if not isinstance(sc, dict):
        return False
    if sc.get("error_code") or sc.get("status") == "invalid_input":
        return True
    return sc.get("disposition") != "ambiguous" and sc.get("status") == "error"


@dataclass
class CutStats:
    """Character cut count and forbidden-source guard counts for one tool call (never holds cut text)."""

    cut_chars: int = 0
    sum11_removed: int = 0
    sum11_reported: bool = False  # named outside a separable entry, so the whole answer was withheld


def cut_text_from_markers(text: str, markers: Sequence[str]) -> tuple[str, int]:
    """Leave out everything from the earliest marker in *markers* to the end of *text*.

    Returns ``(kept_text, cut_chars)``. When no marker appears, *text* is returned unchanged
    byte for byte with ``cut_chars == 0``.
    """
    if not text or not markers:
        return text, 0
    earliest: int | None = None
    for marker in markers:
        if not marker:
            continue
        idx = text.find(marker)
        if idx != -1 and (earliest is None or idx < earliest):
            earliest = idx
    if earliest is None:
        return text, 0
    kept = text[:earliest].rstrip()
    return kept, len(text) - len(kept)


def names_sum11(node: Any) -> bool:
    """True when a text, or any key or value of a JSON node, names the forbidden dictionary."""
    if isinstance(node, str):
        return _SUM11_RE.search(node) is not None
    if isinstance(node, dict):
        return any(names_sum11(k) or names_sum11(v) or _is_sum11_slug(k, v) for k, v in node.items())
    return isinstance(node, list) and any(names_sum11(item) for item in node)


def _is_sum11_slug(key: Any, value: Any) -> bool:
    values = value if isinstance(value, list) else [value]
    return key in _SOURCE_FIELDS and any(isinstance(v, str) and v.strip().casefold() in _SUM11_SLUGS for v in values)


def _names_dictionary(text: str) -> bool:
    return "словник" in text.casefold() or names_sum11(text)


def _is_bare_dictionary_name(text: str) -> bool:
    return _names_dictionary(text) and not any(sign in text for sign in ".,;:")


def _is_dictionary_name_list(lines: Sequence[str]) -> bool:
    """True for bullets that hold nothing but dictionary names, after an optional ``...словники:`` line."""
    first = lines[0].strip()
    items = lines[1:] if first.endswith(":") and "словник" in first.casefold() and not names_sum11(first) else lines
    return all(
        (m := _LIST_ITEM_RE.match(line)) is not None and _is_bare_dictionary_name(line[m.end() :]) for line in items if line.strip()
    )


def _without_sum11_entries(line: str) -> tuple[str, int] | None:
    """Drop the forbidden entries of an inline ``headword — text, dictionary name`` list; None when *line* is not one."""
    matches = list(_INLINE_HEADWORD_ENTRY_RE.finditer(line))
    counts = Counter(m.group(1).casefold() for m in matches)
    starts = [m.start() for m in matches if counts[m.group(1).casefold()] >= 2]
    entries = [line[start:end] for start, end in zip(starts, [*starts[1:], len(line)], strict=True)] if starts else []
    if not entries or names_sum11(line[: starts[0]]) or not all(_names_dictionary(entry) for entry in entries):
        return None
    kept = [entry for entry in entries if not names_sum11(entry)]
    return (line[: starts[0]] + "".join(kept)).rstrip(), len(entries) - len(kept)


def _guard_sum11_text(text: str) -> tuple[str, int, bool]:
    lines = text.splitlines(keepends=True)
    if _is_dictionary_name_list(lines):
        kept = [line for line in lines if not names_sum11(line)]
        return "".join(kept), len(lines) - len(kept), False
    removed = 0
    for idx, line in enumerate(lines):
        if names_sum11(line):
            body = line.rstrip("\r\n")
            if (cleaned := _without_sum11_entries(body)) is None:
                return text, 0, True
            lines[idx] = cleaned[0] + line[len(body) :]
            removed += cleaned[1]
    return "".join(lines), removed, False


def _guard_sum11(node: Any) -> tuple[Any, int, bool]:
    """Remove the forbidden dictionary's own entries and records from a text or JSON node.

    Returns ``(node, removed, left)``. ``left`` means that the name stands where the passage
    around it cannot be told apart, so the caller must not pass on any part of the answer.
    """
    if not names_sum11(node):
        return node, 0, False
    if isinstance(node, str):
        return _guard_sum11_text(node)
    if isinstance(node, list):
        if any(isinstance(item, str) and names_sum11(item) for item in node) and not all(
            isinstance(item, str) and _is_bare_dictionary_name(item) for item in node
        ):
            return node, 0, True
        kept = [item for item in node if not names_sum11(item)]
        return kept, len(node) - len(kept), False
    out: dict[Any, Any] = {}
    removed, left = 0, False
    for key, value in node.items():
        if key == "summary_prose":
            continue
        out[key], value_removed, value_left = _guard_sum11(value)
        removed += value_removed
        left = left or value_left or names_sum11(key) or _is_sum11_slug(key, value)
    if "summary_prose" in node and not removed:  # the summary repeats the records, so it goes when one goes
        out["summary_prose"] = node["summary_prose"]
        left = left or names_sum11(node["summary_prose"])
    return out, removed, left


def _cut_json_markers(node: Any, markers: Sequence[str], stats: CutStats) -> tuple[Any, bool]:
    if not markers:
        return node, False
    if isinstance(node, str):
        kept, cut_n = cut_text_from_markers(node, markers)
        if cut_n:
            stats.cut_chars += cut_n
            return kept, True
        return node, False
    if isinstance(node, list):
        changed = False
        out: list[Any] = []
        for item in node:
            new_item, item_changed = _cut_json_markers(item, markers, stats)
            changed = changed or item_changed
            out.append(new_item)
        return (out, True) if changed else (node, False)
    if isinstance(node, dict):
        changed = False
        out_dict: dict[Any, Any] = {}
        for k, v in node.items():
            new_v, v_changed = _cut_json_markers(v, markers, stats)
            changed = changed or v_changed
            out_dict[k] = new_v
        return (out_dict, True) if changed else (node, False)
    return node, False


def _filter_channel(node: Any, markers: Sequence[str], stats: CutStats) -> Any:
    """Apply ``cut_from`` and the forbidden-source guard to one text or JSON node; an unchanged node is returned as is."""
    node, _ = _cut_json_markers(node, markers, stats)
    guarded, removed, left = _guard_sum11(node)
    stats.sum11_removed += removed
    stats.sum11_reported = stats.sum11_reported or left
    if not removed:
        return node
    stats.cut_chars += max(0, _char_count(node) - _char_count(guarded))
    return guarded


def _char_count(node: Any) -> int:
    return len(node) if isinstance(node, str) else len(json.dumps(node, ensure_ascii=False))


def _filter_text_channel(text: str, markers: Sequence[str], stats: CutStats) -> str:
    if text.lstrip().startswith(("{", "[")):
        try:
            parsed = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            filtered = _filter_channel(parsed, markers, stats)
            return text if filtered is parsed else json.dumps(filtered, ensure_ascii=False, indent=2)
    return str(_filter_channel(text, markers, stats))


def has_valid_content(result: Mapping[str, Any]) -> bool:
    """True when ``content`` is a list of text items, the only shape the dictionary server sends."""
    content = result.get("content")
    return isinstance(content, list) and all(
        isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str) for item in content
    )


def filter_tool_result(result: Mapping[str, Any], spec: ToolSpec) -> tuple[dict[str, Any], CutStats]:
    """Apply ``cut_from`` and the forbidden-source guard without translating labels (used by both languages)."""
    if not has_valid_content(result):
        raise ValueError("Upstream server returned malformed tool content")
    content_stats, sc_stats = CutStats(), CutStats()
    texts = [_filter_text_channel(item["text"], spec.cut_from, content_stats) for item in result["content"]]
    structured = result.get("structuredContent")
    if structured is not None:
        structured = _filter_channel(structured, spec.cut_from, sc_stats)

    # Both channels carry the same answer. Only records say which dictionary each passage comes from.
    withheld = sc_stats.sum11_reported
    if sc_stats.sum11_removed and not withheld:
        texts = [json.dumps(structured, ensure_ascii=False, indent=2)]
    else:
        withheld = withheld or content_stats.sum11_reported or (structured is not None and content_stats.sum11_removed > 0)
    stats = CutStats(
        cut_chars=max(content_stats.cut_chars, sc_stats.cut_chars),
        sum11_removed=max(content_stats.sum11_removed, sc_stats.sum11_removed),
        sum11_reported=withheld,
    )
    if withheld:
        stats.cut_chars += max(sum(map(len, texts)), 0 if structured is None else _char_count(structured))
        texts, structured = [_WITHHELD_TEXT], None
    out: dict[str, Any] = {"content": [{"type": "text", "text": text} for text in texts]}
    if structured is not None:
        out["structuredContent"] = structured
    out["isError"] = _result_is_error(result)
    return out, stats


def transform_tool_result(
    result: Mapping[str, Any],
    spec: ToolSpec,
    *,
    names: str = "latin",
    dropped_counts: Counter[str] | None = None,
    missing_labels: Counter[str] | None = None,
    cut_stats: CutStats | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Apply cuts/guards and transform a ``tools/call`` result using *spec*; return ``(result, remaining_latin_words)``."""
    filtered, stats = filter_tool_result(result, spec)
    if cut_stats is not None:
        cut_stats.cut_chars = stats.cut_chars
        cut_stats.sum11_removed = stats.sum11_removed
        cut_stats.sum11_reported = stats.sum11_reported
    is_error = filtered["isError"]
    out: dict[str, Any] = {
        "content": [
            {
                "type": "text",
                "text": _transform_text_channel(
                    item["text"], spec, is_error=is_error, names=names, dropped_counts=dropped_counts, missing_labels=missing_labels
                ),
            }
            for item in filtered["content"]
        ]
    }
    if filtered.get("structuredContent") is not None:
        out["structuredContent"] = transform_json_value(
            filtered["structuredContent"],
            spec,
            is_error=is_error,
            names=names,
            dropped_counts=dropped_counts,
            missing_labels=missing_labels,
        )
    out["isError"] = is_error
    return out, extract_result_latin_words(out)


def _sanitize_schema_node(schema: Mapping[str, Any]) -> dict[str, Any]:
    clean = {k: schema[k] for k in _SCHEMA_STRUCTURAL_KEYS if k in schema}
    if isinstance(schema.get("items"), dict):
        clean["items"] = _sanitize_schema_node(schema["items"])
    clean.setdefault("type", "string")
    return clean


def _apply_parameter_values_to_schema(prop_schema: dict[str, Any], param: ParameterSpec) -> None:
    if not param.values:
        return
    uk_values = list(param.values.keys())
    if "default" in prop_schema:
        prop_schema["default"] = param.translate_outbound(prop_schema["default"])

    def _map_enum(target: dict[str, Any]) -> None:
        if isinstance(target.get("enum"), list):
            target["enum"] = [param.old_to_new_values.get(v, v) if isinstance(v, str) else v for v in target["enum"]]
        else:
            target["enum"] = uk_values

    if prop_schema.get("type") == "array" and isinstance(prop_schema.get("items"), dict):
        items_schema = dict(prop_schema["items"])
        _map_enum(items_schema)
        prop_schema["items"] = items_schema
    else:
        _map_enum(prop_schema)


def build_exposed_tool(upstream_tool: Mapping[str, Any], spec: ToolSpec, *, names: str = "latin") -> dict[str, Any]:
    """Build one exposed MCP ``Tool`` dictionary from upstream schema and *spec*."""
    raw_schema = upstream_tool.get("inputSchema")
    upstream_schema: dict[str, Any] = raw_schema if isinstance(raw_schema, dict) else {}
    raw_props, raw_required = upstream_schema.get("properties"), upstream_schema.get("required")
    upstream_props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
    required_set = set(raw_required) if isinstance(raw_required, list) else set()

    unknown = sorted(set(spec.param_by_old) - set(upstream_props))
    missing = sorted(required_set - set(spec.param_by_old))
    if unknown or missing:
        raise UpstreamError(f"tools table does not fit {spec.old_name!r}: unknown parameters {unknown!r}, missing required parameters {missing!r}")

    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in spec.parameters:
        raw_prop = upstream_props[param.old_name]
        prop_schema = _sanitize_schema_node(raw_prop) if isinstance(raw_prop, dict) else {"type": "string"}
        prop_schema["description"] = param.description
        _apply_parameter_values_to_schema(prop_schema, param)
        properties[param.new_name] = prop_schema
        if param.old_name in required_set:
            required.append(param.new_name)

    desc = spec.description
    if names == "latin" and spec.display_name and not desc.startswith(f"{spec.display_name}:"):
        desc = f"{spec.display_name}: {desc}"

    exposed: dict[str, Any] = {
        "name": spec.exposed_name(names),
        "description": desc,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }
    if isinstance(upstream_tool.get("annotations"), dict):
        exposed["annotations"] = dict(upstream_tool["annotations"])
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

    def __init__(self, command: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float | None = None) -> None:
        self._command = list(command)
        self._env = dict(env) if env is not None else None
        self._timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self._initialized = False

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is None:
            try:
                # No shell: the installed server's own command, or the operator's --upstream-cmd.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit, python.lang.compatibility.python36-compatibility-Popen2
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
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        return self._proc

    def _write(self, payload: Mapping[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise UpstreamError("upstream sources server stdin is unavailable")
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise UpstreamError(f"upstream write failed: {exc}") from exc

    def _readline(self, deadline: float | None) -> str:
        if self._proc is None or self._proc.stdout is None:
            raise UpstreamError("upstream sources server stdout is unavailable")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamError(f"timed out waiting for upstream stdio reply after {self._timeout}s")
            with selectors.DefaultSelector() as sel:
                sel.register(self._proc.stdout, selectors.EVENT_READ)
                if not sel.select(remaining):
                    raise UpstreamError(f"timed out waiting for upstream stdio reply after {self._timeout}s")
        return self._proc.stdout.readline()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise UpstreamError("upstream sources server stdio pipes are unavailable")
        req_id = self._next_id
        self._next_id += 1
        self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + self._timeout if self._timeout is not None else None

        while True:
            raw = self._readline(deadline)
            if not raw:
                raise UpstreamError(f"upstream sources server closed stdout (exit={proc.poll()})")
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
            except (ValueError, RecursionError) as exc:
                raise UpstreamError(f"upstream returned invalid JSON: {exc}") from exc
            if not isinstance(msg, dict):
                raise UpstreamError("upstream returned non-object JSON-RPC message")
            if msg.get("id") == req_id:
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
        proc, self._proc, self._initialized = self._proc, None, False
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        try:
            proc.wait(timeout=_UPSTREAM_CLOSE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
                proc.wait(timeout=_UPSTREAM_CLOSE_TIMEOUT_S)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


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


def mcp_reply_to_dynamic_tool_response(reply: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a JSON-RPC ``tools/call`` reply into a Codex ``DynamicToolCallResponse``."""
    if "error" in reply:
        err = reply["error"]
        msg = str(err.get("message") or err) if isinstance(err, Mapping) else str(err)
        return {"contentItems": [{"type": "inputText", "text": msg}], "success": False}
    raw_result = reply.get("result")
    if not isinstance(raw_result, Mapping):
        return {"contentItems": [{"type": "inputText", "text": str(raw_result or "")}], "success": False}
    if not has_valid_content(raw_result):
        return {"contentItems": [{"type": "inputText", "text": "Upstream server returned malformed tool content"}], "success": False}
    is_error = _result_is_error(raw_result)
    if (structured := raw_result.get("structuredContent")) is not None:
        return {"contentItems": [{"type": "inputText", "text": json.dumps(structured, ensure_ascii=False)}], "success": not is_error}
    items = [
        {"type": "inputText", "text": entry["text"]} for entry in raw_result["content"]
    ] or [{"type": "inputText", "text": ""}]
    return {"contentItems": items, "success": not is_error}


class SourcesLayerServer:
    """Thin Ukrainian JSON-RPC 2.0 stdio MCP server in front of an upstream ``sources`` server."""

    def __init__(
        self,
        table: ToolsTable,
        upstream: UpstreamClient,
        *,
        record_path: Path | None = None,
        names: str = "latin",
        only_tools: bool = False,
    ) -> None:
        if names not in _NAME_MODES:
            raise ValueError(f"names must be one of {sorted(_NAME_MODES)}, got {names!r}")
        self.table = table
        self.upstream = upstream
        self.record_path = record_path
        self.names = names
        self.only_tools = only_tools
        self.records: list[dict[str, Any]] = []
        self._exposed_tools_cache: list[dict[str, Any]] | None = None

    def list_exposed_tools(self) -> list[dict[str, Any]]:
        return list(self._load_exposed_tools())

    def call_exposed_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return self._handle_tools_call(1, {"name": name, "arguments": dict(arguments)})

    def _append_record(self, entry: dict[str, Any]) -> None:
        self.records.append(entry)
        if self.record_path is not None:
            self.record_path.parent.mkdir(parents=True, exist_ok=True)
            with self.record_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _load_exposed_tools(self) -> list[dict[str, Any]]:
        if self._exposed_tools_cache is not None:
            return self._exposed_tools_cache
        by_name = {
            str(tool["name"]): tool
            for tool in self.upstream.list_tools()
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        }
        exposed: list[dict[str, Any]] = []
        for spec in self.table.tools:
            if spec.old_name not in by_name:
                raise UpstreamError(f"configured tool {spec.old_name!r} is missing from upstream sources server")
            if self.only_tools:
                exposed.append(by_name[spec.old_name])
            else:
                exposed.append(build_exposed_tool(by_name[spec.old_name], spec, names=self.names))
        self._exposed_tools_cache = exposed
        return exposed

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _record_tool_error(self, req_id: Any, spec: ToolSpec, err_obj: dict[str, Any]) -> dict[str, Any]:
        if names_sum11(err_obj):
            err_obj = {"code": err_obj["code"], "message": _WITHHELD_TEXT}
        msg = str(err_obj.get("message", ""))
        self._append_record(
            {
                "tool": spec.exposed_name(self.names),
                "cyrillic_name": spec.display_name,
                "latin_name": spec.wire_name,
                "old_tool": spec.old_name,
                "is_error": True,
                "error": msg,
                "remaining_latin_words": extract_latin_words(msg),
            }
        )
        return {"jsonrpc": "2.0", "id": req_id, "error": err_obj}

    def handle_message(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        if "id" not in message:
            return None
        req_id, method = message.get("id"), message.get("method")
        if not isinstance(method, str):
            return self._rpc_error(req_id, -32600, "Invalid Request")
        params = {} if message.get("params") is None else message.get("params")
        if not isinstance(params, dict):
            return self._rpc_error(req_id, -32602, "Invalid params")
        if method in {"server/discover", "ping"}:
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "initialize":
            proto = params.get("protocolVersion")
            srv_name = "sources" if self.only_tools else self.table.server_wire_name
            srv_inst = "sources" if self.only_tools else self.table.server_display_name
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto if isinstance(proto, str) and proto else _DEFAULT_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": srv_name, "version": _SERVER_VERSION},
                    "instructions": srv_inst,
                },
            }
        if method == "tools/list":
            try:
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._load_exposed_tools()}}
            except UpstreamError as exc:
                return self._rpc_error(req_id, -32000, str(exc))
        if method == "tools/call":
            return self._handle_tools_call(req_id, params)
        return self._rpc_error(req_id, -32601, f"Method not found: {method}")

    def _handle_tools_call(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str):
            spec = None
        elif self.only_tools:
            spec = self.table.by_old_name.get(tool_name)
        else:
            spec = self.table.tool_by_exposed_name(tool_name, self.names)
        if spec is None:
            return self._rpc_error(req_id, -32601, f"Unknown tool: {tool_name}")
        raw_args = {} if params.get("arguments") is None else params.get("arguments")
        if not isinstance(raw_args, dict):
            return self._rpc_error(req_id, -32602, "Tool arguments must be an object")

        if self.only_tools:
            upstream_args = dict(raw_args)
        else:
            upstream_args = {}
            for arg_k, arg_v in raw_args.items():
                if not isinstance(arg_k, str) or arg_k not in spec.param_by_new:
                    return self._rpc_error(req_id, -32602, f"Unknown parameter: {arg_k}")
                pspec = spec.param_by_new[arg_k]
                upstream_args[pspec.old_name] = pspec.translate_inbound(arg_v)

        try:
            upstream_reply = self.upstream.call_tool(spec.old_name, upstream_args)
        except UpstreamError as exc:
            return self._record_tool_error(req_id, spec, {"code": -32000, "message": str(exc)})
        if not isinstance(upstream_reply, dict):
            return self._record_tool_error(req_id, spec, {"code": -32000, "message": "Upstream server returned non-object response"})
        if "error" in upstream_reply:
            err = upstream_reply["error"]
            err_obj = dict(err) if isinstance(err, dict) and "code" in err and "message" in err else {"code": -32000, "message": str(err)}
            return self._record_tool_error(req_id, spec, err_obj)
        raw_result = upstream_reply.get("result")
        if not isinstance(raw_result, dict):
            return self._record_tool_error(req_id, spec, {"code": -32000, "message": "Upstream server returned invalid tool result"})

        dropped_counts: Counter[str] = Counter()
        missing_labels: Counter[str] = Counter()
        cut_stats = CutStats()
        try:
            if self.only_tools:
                transformed, cut_stats = filter_tool_result(raw_result, spec)
                latin_words = extract_result_latin_words(transformed)
            else:
                transformed, latin_words = transform_tool_result(
                    raw_result,
                    spec,
                    names=self.names,
                    dropped_counts=dropped_counts,
                    missing_labels=missing_labels,
                    cut_stats=cut_stats,
                )
        except ValueError as exc:
            return self._record_tool_error(req_id, spec, {"code": -32000, "message": str(exc)})
        self._append_record(
            {
                "tool": spec.old_name if self.only_tools else spec.exposed_name(self.names),
                "cyrillic_name": spec.display_name,
                "latin_name": spec.wire_name,
                "old_tool": spec.old_name,
                "is_error": transformed["isError"],
                "cut_chars": cut_stats.cut_chars,
                "sum11_outside_cut_removed": cut_stats.sum11_removed,
                "sum11_outside_cut_reported": cut_stats.sum11_reported,
                "dropped_count": sum(dropped_counts.values()),
                "dropped_fields": dict(dropped_counts.most_common()),
                "missing_labels": sorted(missing_labels),
                "missing_label_counts": dict(missing_labels.most_common()),
                "remaining_latin_words": sorted(set(latin_words)),
                "remaining_latin_counts": dict(Counter(latin_words).most_common()),
            }
        )
        return {"jsonrpc": "2.0", "id": req_id, "result": transformed}

    def serve_stdio(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
        try:
            for raw in stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
                except (ValueError, RecursionError):
                    reply: dict[str, Any] | None = self._rpc_error(None, -32700, "Parse error")
                else:
                    reply = self.handle_message(message) if isinstance(message, dict) else self._rpc_error(None, -32600, "Invalid Request")
                if reply is not None:
                    stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                    stdout.flush()
        finally:
            self.upstream.close()
        return 0


def _build_upstream(args: argparse.Namespace) -> UpstreamClient:
    if getattr(args, "upstream_cmd", None):
        return StdioUpstreamClient(args.upstream_cmd)
    cmd, env = default_sources_command()
    return StdioUpstreamClient(cmd, env=env)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.sources_layer",
        description="Ukrainian stdio MCP layer over the existing sources dictionary server.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tools", type=Path, default=None, help="Path to the JSON tools table (Ukrainian layer).")
    mode.add_argument(
        "--only-tools",
        dest="only_tools",
        type=Path,
        default=None,
        help="Path to the JSON tools table (English passthrough with cut_from and forbidden-source guard).",
    )
    parser.add_argument("--names", choices=("cyrillic", "latin"), default="latin", help="Wire tool name script.")
    parser.add_argument("--record", type=Path, default=None, help=f"Optional JSONL tool-call log (or set {_RECORD_ENV}).")
    parser.add_argument("--upstream-cmd", nargs="+", default=None, help="Optional explicit stdio command for upstream sources.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    only_tools = args.only_tools is not None
    readers, _ = sources_tool_sets(sources_server_launch()[1])
    table = load_tools_table(args.only_tools if only_tools else args.tools, readers=readers)
    record_path = args.record or (Path(os.environ[_RECORD_ENV]) if os.environ.get(_RECORD_ENV) else None)
    server = SourcesLayerServer(table, _build_upstream(args), record_path=record_path, names=args.names, only_tools=only_tools)
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())

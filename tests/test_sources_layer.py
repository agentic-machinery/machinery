"""Offline contract tests for lu_machinery.ops.sources_layer (no model, no network)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common import json_depth
from lu_machinery.ops import sources_layer

# TEST TABLE — not specialist vocabulary; used only to test layer mechanics.
_TEST_TABLE_DATA: dict[str, Any] = {
    "_comment": "TEST TABLE — not for production use",
    "server": "словник",
    "labels": {
        "No results found.": "Нічого не знайдено.",
        "NOT FOUND in VESUM. This word form may not exist in standard Ukrainian.": "НЕ ЗНАЙДЕНО у ВЕСУМ.",
        "not found": "не знайдено",
        "analyses": "розборів",
        "distinct lemmas": "окремих лем",
        "distinct lemma": "окрема лема",
        "matches in VESUM": "збігів у ВЕСУМ",
        "forms across": "форм у",
        "POS": "част. мови",
        "has_archaic_forms": "є_застарілі_форми",
        "forms": "форм",
        "lemma": "лема",
        "pos": "частина_мови",
        "tags": "позначки",
        "tag_gloss": "розшифрування_позначок",
        "is_archaic": "застаріле",
        "False": "ні",
        "True": "так",
        "adj": "прикм",
        "noun": "імен",
        "verb": "дієсл",
        "m": "чол",
        "f": "жін",
        "s": "одн",
        "inanim": "неіст",
        "v_naz": "наз",
        "v_dav": "дав",
        "compb": "звич",
        "adjective": "прикметник",
        "masculine": "чоловічий",
        "nominative": "називний",
        "positive degree": "звичайний ступінь",
        "Gender": "рід",
        "Fem": "жін",
        "Number": "число",
        "Sing": "одн",
        "upos": "чм",
        "NOUN": "ІМЕН",
        "Result": "Результат",
        "Found": "Знайдено",
        "results": "результатів",
        "in": "у",
        "for": "для",
        "Headword": "Заголовне слово",
        "Lemma": "Лема",
        "Volume": "Том",
        "Page": "Сторінка",
        "Etymology": "Етимологія",
        "Source": "Джерело",
        "Text": "Текст",
        "Locator": "Посилання",
        "Section": "Розділ",
        "Other matches": "Інші збіги",
        "URL": "Адреса",
        "Record": "Запис",
        "Paradigm for": "Парадигма для",
        "ok": "гаразд",
        "status": "стан",
        "hits": "збіги",
        "match_count": "кількість_збігів",
        "lemma_count": "кількість_лем",
        "query": "запит",
        "tool": "інструмент",
        "disposition": "висновок",
        "supported": "підтверджено",
        "not_found": "не_знайдено",
        "empty": "порожньо",
        "success": "успіх",
        "summary_prose": "підсумок",
        "is_modern_codified": "сучасна_норма",
        "has_archaic_form": "має_застарілу_форму",
        "has_only_archaic_form": "лише_застаріла_форма",
    },
    "tools": [
        {
            "old_name": "verify_word",
            "new_name": "перевірити_слово",
            "description": "Тестовий опис: перевірка слова.",
            "parameters": {
                "word": {"new_name": "слово", "description": "Тестовий опис параметра слова."},
            },
        },
        {
            "old_name": "verify_lemma",
            "new_name": "перевірити_лему",
            "description": "Тестовий опис: перевірка леми.",
            "parameters": {
                "lemma": {"new_name": "лема", "description": "Тестовий опис параметра леми."},
            },
        },
        {
            "old_name": "verify_stress",
            "new_name": "перевірити_наголос",
            "description": "Тестовий опис: перевірка наголосу.",
            "parameters": {
                "word": {"new_name": "слово", "description": "Тестовий опис параметра слова."},
            },
        },
        {
            "old_name": "check_modern_form",
            "new_name": "перевірити_сучасність",
            "description": "Тестовий опис: сучасна форма.",
            "parameters": {
                "word": {"new_name": "слово", "description": "Тестовий опис параметра слова."},
            },
        },
        {
            "old_name": "query_ulif",
            "new_name": "запит_уліф",
            "description": "Тестовий опис: парадигма УЛІФ.",
            "parameters": {
                "word": {"new_name": "слово", "description": "Тестовий опис параметра слова."},
            },
        },
        {
            "old_name": "query_ulif_records",
            "new_name": "записи_уліф",
            "description": "Тестовий опис: записи УЛІФ.",
            "parameters": {
                "words": {"new_name": "слова", "description": "Тестовий опис списку слів."},
            },
        },
        {
            "old_name": "query_sum20",
            "new_name": "запит_сум20",
            "description": "Тестовий опис: СУМ-20.",
            "parameters": {
                "word": {"new_name": "слово", "description": "Тестовий опис параметра слова."},
            },
        },
        {
            "old_name": "query_pravopys",
            "new_name": "запит_правопис",
            "description": "Тестовий опис: Правопис 2019.",
            "parameters": {
                "topic": {"new_name": "тема", "description": "Тестовий опис теми."},
            },
        },
        {
            "old_name": "search_style_guide",
            "new_name": "пошук_стилістики",
            "description": "Тестовий опис: стилістичний порадник.",
            "parameters": {
                "query": {"new_name": "запит", "description": "Тестовий опис запиту."},
                "limit": {"new_name": "межа", "description": "Тестовий опис межі."},
            },
        },
        {
            "old_name": "search_esum",
            "new_name": "пошук_есум",
            "description": "Тестовий опис: ЕСУМ.",
            "parameters": {
                "query": {"new_name": "запит", "description": "Тестовий опис запиту."},
                "limit": {"new_name": "межа", "description": "Тестовий опис межі."},
            },
        },
    ],
}


_UPSTREAM_TOOLS_LIST: list[dict[str, Any]] = [
    {
        "name": "verify_word",
        "description": "English description that must never be exposed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "word": {"type": "string", "description": "English word description"},
                "pos_filter": {"type": "string", "description": "Unexposed optional filter"},
            },
            "required": ["word"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "verify_lemma",
        "description": "English verify_lemma",
        "inputSchema": {
            "type": "object",
            "properties": {"lemma": {"type": "string", "description": "English lemma"}},
            "required": ["lemma"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "verify_stress",
        "description": "English verify_stress",
        "inputSchema": {
            "type": "object",
            "properties": {"word": {"type": "string", "description": "English word"}},
            "required": ["word"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "check_modern_form",
        "description": "English check_modern_form",
        "inputSchema": {
            "type": "object",
            "properties": {"word": {"type": "string", "description": "English word"}},
            "required": ["word"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "query_ulif",
        "description": "English query_ulif",
        "inputSchema": {
            "type": "object",
            "properties": {"word": {"type": "string", "description": "English word"}},
            "required": ["word"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "query_ulif_records",
        "description": "English query_ulif_records",
        "inputSchema": {
            "type": "object",
            "properties": {
                "words": {
                    "type": "array",
                    "items": {"type": "string", "description": "English item desc"},
                    "description": "English words desc",
                }
            },
            "required": ["words"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "query_sum20",
        "description": "English query_sum20",
        "inputSchema": {
            "type": "object",
            "properties": {"word": {"type": "string", "description": "English word"}},
            "required": ["word"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "query_pravopys",
        "description": "English query_pravopys",
        "inputSchema": {
            "type": "object",
            "properties": {"topic": {"type": "string", "description": "English topic"}},
            "required": ["topic"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "search_style_guide",
        "description": "English search_style_guide",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "English query"},
                "limit": {"type": "integer", "default": 5, "description": "English limit"},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "search_esum",
        "description": "English search_esum",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "English query"},
                "limit": {"type": "integer", "default": 5, "description": "English limit"},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    # Extra upstream tool NOT in _TEST_TABLE_DATA; must never be exposed.
    {
        "name": "query_wikipedia",
        "description": "Unexposed upstream tool",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
]


def _recorded_responses() -> dict[tuple[str, str], dict[str, Any]]:
    """Recorded offline answers for each tool in _TEST_TABLE_DATA (plus error/not-found cases)."""
    return {
        ("verify_word", "синій"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "1 analyses (1 distinct lemma)\n\n"
                            "'синій' — matches in VESUM:\n\n"
                            "- **lemma**: синій  |  **pos**: adj  |  "
                            "**tags**: `adj:m:v_naz:compb`  |  **is_archaic**: False"
                        ),
                    }
                ],
                "structuredContent": {
                    "schema": "sources.tool-result.v1",
                    "tool": "verify_word",
                    "status": "ok",
                    "disposition": "supported",
                    "success": True,
                    "evidence_identifiers": ["vesum:abc123"],
                    "query": {"word": "синій"},
                    "match_count": 1,
                    "lemma_count": 1,
                    "hits": [
                        {
                            "lemma": "синій",
                            "pos": "adj",
                            "tags": "adj:m:v_naz:compb",
                            "is_archaic": False,
                            "tag_gloss": "adjective; masculine; nominative; positive degree",
                        }
                    ],
                    "summary_prose": (
                        "1 analyses (1 distinct lemma)\n\n"
                        "'синій' — matches in VESUM:\n\n"
                        "- **lemma**: синій  |  **pos**: adj  |  "
                        "**tags**: `adj:m:v_naz:compb`  |  **is_archaic**: False"
                    ),
                },
                "isError": False,
            },
        },
        ("verify_word", "абвгґ"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "0 analyses (0 distinct lemmas)\n\n"
                            "'абвгґ' — NOT FOUND in VESUM. This word form may not exist in standard Ukrainian."
                        ),
                    }
                ],
                "structuredContent": {
                    "schema": "sources.tool-result.v1",
                    "tool": "verify_word",
                    "status": "empty",
                    "disposition": "not_found",
                    "success": False,
                    "query": {"word": "абвгґ"},
                    "match_count": 0,
                    "lemma_count": 0,
                    "hits": [],
                    "summary_prose": (
                        "0 analyses (0 distinct lemmas)\n\n"
                        "'абвгґ' — NOT FOUND in VESUM. This word form may not exist in standard Ukrainian."
                    ),
                },
                "isError": False,
            },
        },
        ("verify_lemma", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "1 analyses (1 distinct lemma)\n\n"
                            "'хата' — forms across 1 POS (has_archaic_forms: False):\n\n"
                            "### noun (1 forms)\n"
                            "- хаті  |  `noun:inanim:f:v_dav`  |  **is_archaic**: False"
                        ),
                    }
                ],
                "structuredContent": {
                    "tool": "verify_lemma",
                    "status": "ok",
                    "match_count": 1,
                    "lemma_count": 1,
                    "hits": [{"lemma": "хата", "pos": "noun", "tags": "noun:inanim:f:v_dav"}],
                },
                "isError": False,
            },
        },
        ("verify_stress", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "хата — ok: ха́та"}],
                "structuredContent": {
                    "tool": "verify_stress",
                    "status": "ok",
                    "hits": [
                        {
                            "stressed_form": "ха́та",
                            "required_tags": ["Gender=Fem", "Number=Sing", "upos=NOUN"],
                            "grammatical_tags": [["noun", "f"], ["v_naz", "s"]],
                            "evidence": [{"grammatical_tags": '["noun", "f"]'}],
                        }
                    ],
                },
                "isError": False,
            },
        },
        ("check_modern_form", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "is_modern_codified": True,
                                "has_archaic_form": False,
                                "has_only_archaic_form": False,
                            }
                        ),
                    }
                ],
                "isError": False,
            },
        },
        ("query_ulif", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "Paradigm for 'хата':\n\nвідмінок | однина | множина\nназивний | ха́та | хати́",
                    }
                ],
                "isError": False,
            },
        },
        ("query_ulif_records", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "status": "ok",
                                "official_url": "https://lcorp.ulif.org.ua/dictua",
                                "text": "У записі згадано англійське слово not found і lemma.",
                            },
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": False,
            },
        },
        ("query_sum20", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "**СУМ-20 — хата**\n"
                            "**Source**: Словник української мови у 20 томах\n"
                            "**URL**: https://slovnyk.me/dict/newsum/khata\n"
                            "**Record**: slovnyk.me newsum · 2026\n"
                            "хата ХА́ТА, и, ж. 1. Сільська житлова будівля; "
                            "цитата з англійським словом not found, lemma, Result 1 та числом 2019."
                        ),
                    }
                ],
                "isError": False,
            },
        },
        ("query_pravopys", "апостроф"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "**Український правопис (2019), § 7. Апостроф**\n"
                            "**Locator**: Український правопис. Київ: Наукова думка, 2019, § 7, с. 13–14\n"
                            "**Source**: https://www.ulif.org.ua/system/files/pravopus-new.pdf\n"
                            "**Section**: I. ПРАВОПИС\n"
                            "**Other matches**: § 138 Апостроф\n\n"
                            "§ 7. Роздільність вимови; у прикладі збережено слово English, not found і число 2019."
                        ),
                    }
                ],
                "structuredContent": {
                    "tool": "query_pravopys",
                    "status": "ok",
                    "match_count": 1,
                    "hits": [
                        {
                            "locator": "Український правопис, 2019, § 7",
                            "text": "§ 7. У прикладі збережено слово English, not found і число 2019.",
                        }
                    ],
                },
                "isError": False,
            },
        },
        ("search_style_guide", "приймати"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            'Found 1 results in **Антоненко-Давидович** for: "приймати"\n\n'
                            "### Result 1\n"
                            "- **Headword**: Приймати участь – брати участь\n"
                            "- **Source**: Антоненко-Давидович\n"
                            '- **Text**: Цитата «not found» і слово English, а також lemma та https://example.org/lemma.\n'
                            "Другий рядок словникової статті зі словом Result і числом 42."
                        ),
                    }
                ],
                "structuredContent": {
                    "tool": "search_style_guide",
                    "status": "ok",
                    "match_count": 1,
                    "hits": [
                        {
                            "id": 42,
                            "word": "Приймати участь – брати участь",
                            "text": 'Цитата «not found» і слово English, а також lemma та https://example.org/lemma.',
                        }
                    ],
                },
                "isError": False,
            },
        },
        ("search_esum", "хата"): {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            'Found 1 results in **ЕСУМ** for: "хата"\n\n'
                            "### Result 1\n"
                            "- **Lemma**: хата\n"
                            "- **Volume**: 6\n"
                            "- **Page**: 160\n"
                            "- **Etymology**: хата «житло», лат. Muscicapa striata; слово not found не змінювати."
                        ),
                    }
                ],
                "isError": False,
            },
        },
    }


class _FakeUpstream:
    """In-memory recorded upstream server for offline tests."""

    def __init__(
        self,
        *,
        tools: list[dict[str, Any]] | None = None,
        responses: dict[tuple[str, str], dict[str, Any]] | None = None,
        override_call: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._tools = _UPSTREAM_TOOLS_LIST if tools is None else tools
        self._responses = _recorded_responses() if responses is None else responses
        self._override_call = override_call
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._tools)

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        args = dict(arguments)
        self.calls.append((name, args))
        if self._override_call is not None:
            return self._override_call(name, args)
        key_val = ""
        for field_name in ("word", "lemma", "topic", "query"):
            if field_name in args:
                key_val = str(args[field_name])
                break
        if not key_val and "words" in args and isinstance(args["words"], list) and args["words"]:
            key_val = str(args["words"][0])
        if (name, key_val) in self._responses:
            return self._responses[(name, key_val)]
        # Fallback to first recorded answer for that tool.
        for (tool_name, _), payload in self._responses.items():
            if tool_name == name:
                return payload
        raise sources_layer.UpstreamError(f"no recorded fixture for {name}")

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("ukrainian", "expected"),
    [
        ("Алушта", "Alushta"),
        ("Борщагівка", "Borshchahivka"),
        ("Вінниця", "Vinnytsia"),
        ("Гадяч", "Hadiach"),
        ("Згурський", "Zghurskyi"),
        ("Розгон", "Rozghon"),
        ("Ґалаґан", "Galagan"),
        ("Єнакієве", "Yenakiieve"),
        ("Гаєвич", "Haievych"),
        ("Короп'є", "Koropie"),
        ("Запоріжжя", "Zaporizhzhia"),
        ("Їжакевич", "Yizhakevych"),
        ("Мар'їне", "Marine"),
        ("Йосипівка", "Yosypivka"),
        ("Олексій", "Oleksii"),
        ("Юрій", "Yurii"),
        ("Корюківка", "Koriukivka"),
        ("Яготин", "Yahotyn"),
        ("Знам'янка", "Znamianka"),
        ("перевірити_слово", "pereviryty_slovo"),
        ("перевірити_якість", "pereviryty_yakist"),
        ("словник", "slovnyk"),
    ],
)
def test_transliterate_uk_2010_follows_kmu_resolution_55(ukrainian: str, expected: str) -> None:
    """KMU Resolution No. 55 (2010) rules including зг->zgh, word-initial є/ї/й/ю/я, and apostrophe."""
    assert sources_layer.transliterate_uk_2010(ukrainian) == expected


def test_table_validation_rejects_numeric_labels_and_oversized_wire_names(tmp_path: Path) -> None:
    """Table validation refuses numeric label keys and Gemini-oversized mcp_<server>_<tool> names."""
    bad_numeric = dict(_TEST_TABLE_DATA, labels={"2019": "рік"})
    with pytest.raises(ValueError, match="bare numbers"):
        sources_layer.parse_tools_table(bad_numeric)

    long_tool = dict(_TEST_TABLE_DATA["tools"][0], new_name="перевірити_" + "слово_" * 12)
    bad_len = dict(_TEST_TABLE_DATA, tools=[long_tool])
    with pytest.raises(ValueError, match="64 characters"):
        sources_layer.parse_tools_table(bad_len)

    table_path = tmp_path / "test_tools.json"
    table_path.write_text(json.dumps(_TEST_TABLE_DATA, ensure_ascii=False), encoding="utf-8")
    assert sources_layer.server_name_from_file(table_path) == "slovnyk"


def test_tools_list_exposes_only_table_tools_with_ukrainian_metadata_and_cyrillic_params() -> None:
    """Only table-listed tools and parameters appear; descriptions are Ukrainian; unexposed tools fail."""
    table = sources_layer.parse_tools_table(_TEST_TABLE_DATA)
    upstream = _FakeUpstream()
    server = sources_layer.SourcesLayerServer(table, upstream)

    init_reply = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    assert init_reply is not None
    assert init_reply["result"]["serverInfo"]["name"] == "slovnyk"

    list_reply = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert list_reply is not None
    tools = list_reply["result"]["tools"]
    names = [t["name"] for t in tools]
    assert len(names) == len(_TEST_TABLE_DATA["tools"])
    assert "pereviryty_slovo" in names
    assert "query_wikipedia" not in names
    assert "verify_word" not in names

    verify_tool = next(t for t in tools if t["name"] == "pereviryty_slovo")
    assert verify_tool["description"] == "Тестовий опис: перевірка слова."
    assert list(verify_tool["inputSchema"]["properties"]) == ["слово"]
    assert verify_tool["inputSchema"]["required"] == ["слово"]
    assert verify_tool["inputSchema"]["properties"]["слово"]["description"] == "Тестовий опис параметра слова."
    assert verify_tool["annotations"] == {"readOnlyHint": True, "destructiveHint": False}

    # Nested items descriptions from upstream must be stripped.
    ulif_records = next(t for t in tools if t["name"] == "zapysy_ulif")
    assert "description" not in ulif_records["inputSchema"]["properties"]["слова"]["items"]

    # Calling an unexposed upstream tool or unknown parameter returns JSON-RPC error, not "not found".
    refused_tool = server.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "verify_word", "arguments": {}}}
    )
    assert refused_tool is not None and refused_tool["error"]["code"] == -32601

    refused_param = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"word": "синій"}},
        }
    )
    assert refused_param is not None and refused_param["error"]["code"] == -32602


def test_recorded_answers_replace_labels_and_preserve_dictionary_text_quotes_urls_and_numbers(
    tmp_path: Path,
) -> None:
    """Every recorded tool replaces table labels while keeping dictionary text, English words in text, URLs, and numbers intact."""
    table = sources_layer.parse_tools_table(_TEST_TABLE_DATA)
    upstream = _FakeUpstream()
    record_file = tmp_path / "record.jsonl"
    server = sources_layer.SourcesLayerServer(table, upstream, record_path=record_file)

    # 1. verify_word (found): field names, VESUM tags, tag_gloss replaced; numbers & lemma preserved.
    r_word = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"слово": "синій"}},
        }
    )
    assert r_word is not None and "result" in r_word
    assert upstream.calls[-1] == ("verify_word", {"word": "синій"})
    text_word = r_word["result"]["content"][0]["text"]
    assert "1 розборів (1 окрема лема)" in text_word
    assert "**лема**: синій" in text_word
    assert "**частина_мови**: прикм" in text_word
    assert "`прикм:чол:наз:звич`" in text_word
    assert "**застаріле**: ні" in text_word
    sc_word = r_word["result"]["structuredContent"]
    assert sc_word["інструмент"] == "pereviryty_slovo"
    assert sc_word["кількість_збігів"] == 1
    assert sc_word["запит"] == {"слово": "синій"}
    assert sc_word["збіги"][0]["позначки"] == "прикм:чол:наз:звич"
    assert sc_word["збіги"][0]["розшифрування_позначок"] == "прикметник; чоловічий; називний; звичайний ступінь"
    assert sc_word["evidence_identifiers"] == ["vesum:abc123"]  # unmapped key + source address untouched

    # 2. verify_word (not found): message replaced by table, numbers & quoted word preserved.
    r_missing = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"слово": "абвгґ"}},
        }
    )
    assert r_missing is not None
    assert "'абвгґ' — НЕ ЗНАЙДЕНО у ВЕСУМ." in r_missing["result"]["content"][0]["text"]
    assert r_missing["result"]["structuredContent"]["висновок"] == "не_знайдено"

    # 3. verify_lemma: heading, backticked VESUM tags replaced; word form & count preserved.
    r_lemma = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "pereviryty_lemu", "arguments": {"лема": "хата"}},
        }
    )
    assert r_lemma is not None
    text_lemma = r_lemma["result"]["content"][0]["text"]
    assert "### імен (1 форм)" in text_lemma
    assert "- хаті  |  `імен:неіст:жін:дав`  |  **застаріле**: ні" in text_lemma

    # 4. verify_stress: status label + required_tags + nested grammatical_tags replaced; stressed form kept.
    r_stress = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "pereviryty_naholos", "arguments": {"слово": "хата"}},
        }
    )
    assert r_stress is not None
    assert r_stress["result"]["content"][0]["text"] == "хата — гаразд: ха́та"
    stress_hit = r_stress["result"]["structuredContent"]["збіги"][0]
    assert stress_hit["stressed_form"] == "ха́та"
    assert stress_hit["required_tags"] == ["рід=жін", "число=одн", "чм=ІМЕН"]
    assert stress_hit["grammatical_tags"] == [["імен", "жін"], ["наз", "одн"]]
    assert stress_hit["evidence"][0]["grammatical_tags"] == '["імен", "жін"]'

    # 5. check_modern_form: JSON text channel keys replaced, booleans kept.
    r_modern = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "pereviryty_suchasnist", "arguments": {"слово": "хата"}},
        }
    )
    assert r_modern is not None
    modern_json = json_depth.loads(r_modern["result"]["content"][0]["text"], max_depth=128)
    assert modern_json == {"сучасна_норма": True, "має_застарілу_форму": False, "лише_застаріла_форма": False}

    # 6. query_ulif: paradigm header replaced, Ukrainian table untouched, zero remaining Latin.
    r_ulif = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "zapyt_ulif", "arguments": {"слово": "хата"}},
        }
    )
    assert r_ulif is not None
    assert r_ulif["result"]["content"][0]["text"].startswith("Парадигма для 'хата':")
    assert server.records[-1]["remaining_latin_words"] == []

    # 7. query_ulif_records: JSON text field & official_url stay untouched even with English label words inside.
    r_ulif_rec = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "zapysy_ulif", "arguments": {"слова": ["хата"]}},
        }
    )
    assert r_ulif_rec is not None
    rec_json = json_depth.loads(r_ulif_rec["result"]["content"][0]["text"], max_depth=128)
    assert rec_json["стан"] == "гаразд"
    assert rec_json["official_url"] == "https://lcorp.ulif.org.ua/dictua"
    assert rec_json["text"] == "У записі згадано англійське слово not found і lemma."

    # 8. query_sum20: labels replaced; URL and dictionary body with English words stay completely unchanged.
    r_sum20 = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "zapyt_sum20", "arguments": {"слово": "хата"}},
        }
    )
    assert r_sum20 is not None
    text_sum20 = r_sum20["result"]["content"][0]["text"]
    assert "**Джерело**: Словник української мови у 20 томах" in text_sum20
    assert "**Адреса**: https://slovnyk.me/dict/newsum/khata" in text_sum20
    assert "**Запис**: slovnyk.me newsum · 2026" in text_sum20
    assert "цитата з англійським словом not found, lemma, Result 1 та числом 2019." in text_sum20

    # 9. query_pravopys: metadata labels replaced; locator, URL, and rule body with English word stay unchanged.
    r_prav = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "zapyt_pravopys", "arguments": {"тема": "апостроф"}},
        }
    )
    assert r_prav is not None
    text_prav = r_prav["result"]["content"][0]["text"]
    assert "**Посилання**: Український правопис. Київ: Наукова думка, 2019, § 7, с. 13–14" in text_prav
    assert "**Джерело**: https://www.ulif.org.ua/system/files/pravopus-new.pdf" in text_prav
    assert "§ 7. Роздільність вимови; у прикладі збережено слово English, not found і число 2019." in text_prav
    assert r_prav["result"]["structuredContent"]["збіги"][0]["text"] == (
        "§ 7. У прикладі збережено слово English, not found і число 2019."
    )

    # 10. search_style_guide: heading and field labels replaced; multiline dictionary text with English words untouched.
    r_style = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "poshuk_stylistyky", "arguments": {"запит": "приймати", "межа": 1}},
        }
    )
    assert r_style is not None
    text_style = r_style["result"]["content"][0]["text"]
    assert "### Результат 1" in text_style
    assert "- **Заголовне слово**: Приймати участь – брати участь" in text_style
    assert '- **Текст**: Цитата «not found» і слово English, а також lemma та https://example.org/lemma.' in text_style
    assert "Другий рядок словникової статті зі словом Result і числом 42." in text_style
    # Unchanged English words inside dictionary text are listed in the residual-Latin record (AC-04).
    assert {"English", "Result", "lemma", "not", "found"} <= set(server.records[-1]["remaining_latin_words"])

    # 11. search_esum: labels replaced; numbers and Latin botanical citation + English word in etymology untouched.
    r_esum = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "poshuk_esum", "arguments": {"запит": "хата", "межа": 1}},
        }
    )
    assert r_esum is not None
    text_esum = r_esum["result"]["content"][0]["text"]
    assert "- **Лема**: хата" in text_esum
    assert "- **Том**: 6" in text_esum
    assert "- **Сторінка**: 160" in text_esum
    assert "- **Етимологія**: хата «житло», лат. Muscicapa striata; слово not found не змінювати." in text_esum

    # Record file contains one JSONL line per tool call.
    recorded_lines = [
        json_depth.loads(line, max_depth=128)
        for line in record_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(recorded_lines) == 11
    assert "English" in recorded_lines[9]["remaining_latin_words"]


def test_errors_stay_errors_and_never_become_not_found() -> None:
    """Protocol errors, MCP isError results, envelope status=error, and transport crashes stay errors (AC-05)."""
    table = sources_layer.parse_tools_table(_TEST_TABLE_DATA)

    # 1. Upstream JSON-RPC error stays a JSON-RPC error.
    rpc_err_upstream = _FakeUpstream(
        override_call=lambda _n, _a: {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32001, "message": "database offline"},
        }
    )
    srv1 = sources_layer.SourcesLayerServer(table, rpc_err_upstream)
    rep1 = srv1.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"слово": "хата"}},
        }
    )
    assert rep1 is not None and "error" in rep1 and "result" not in rep1
    assert rep1["error"]["code"] == -32001
    assert "not found" not in rep1["error"]["message"].lower()
    assert "не знайдено" not in rep1["error"]["message"].lower()

    # 2. Upstream MCP tool result with isError=True stays isError=True even if text mentions "not found".
    tool_err_upstream = _FakeUpstream(
        override_call=lambda _n, _a: {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "Tool call failed: database file not found."}],
                "isError": True,
            },
        }
    )
    srv2 = sources_layer.SourcesLayerServer(table, tool_err_upstream)
    rep2 = srv2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"слово": "хата"}},
        }
    )
    assert rep2 is not None and rep2["result"]["isError"] is True
    assert rep2["result"]["content"][0]["text"] == "Tool call failed: database file not found."
    assert srv2.records[-1]["is_error"] is True

    # 3. Structured envelope status="error" stays status="error", never turns into empty/not_found.
    env_err_upstream = _FakeUpstream(
        override_call=lambda _n, _a: {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "invalid_input: unknown filter"}],
                "structuredContent": {
                    "tool": "verify_word",
                    "status": "error",
                    "error_code": "invalid_input",
                    "match_count": 0,
                    "hits": [],
                },
                "isError": False,
            },
        }
    )
    srv3 = sources_layer.SourcesLayerServer(table, env_err_upstream)
    rep3 = srv3.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"слово": "хата"}},
        }
    )
    assert rep3 is not None
    assert rep3["result"]["structuredContent"]["стан"] == "error"
    assert rep3["result"]["structuredContent"]["error_code"] == "invalid_input"
    assert srv3.records[-1]["is_error"] is True

    # 4. Transport/process failure becomes JSON-RPC error -32000, never "not found".
    def _boom(_n: str, _a: dict[str, Any]) -> dict[str, Any]:
        raise sources_layer.UpstreamError("upstream sources server crashed")

    srv4 = sources_layer.SourcesLayerServer(table, _FakeUpstream(override_call=_boom))
    rep4 = srv4.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "pereviryty_slovo", "arguments": {"слово": "хата"}},
        }
    )
    assert rep4 is not None and rep4["error"]["code"] == -32000
    assert "crashed" in rep4["error"]["message"]


def test_sample_audit_runs_ten_questions_and_lists_remaining_latin_words() -> None:
    """The AC-04 sample audit executes 10 sample questions and lists every remaining Latin word."""
    table = sources_layer.parse_tools_table(_TEST_TABLE_DATA)
    upstream = _FakeUpstream()
    server = sources_layer.SourcesLayerServer(table, upstream)

    report = sources_layer.run_sample_audit(server)
    assert len(report) == 10
    assert upstream.closed is True

    formatted = sources_layer.format_sample_audit(report)
    assert "1. [OK] pereviryty_slovo" in formatted
    assert "10. [OK] poshuk_stylistyky" in formatted
    assert "All remaining Latin words" in formatted
    # Unmapped English word in dictionary text is surfaced in the report; MCP wrapper keys are not.
    assert "English" in formatted
    assert "isError" not in formatted
    assert "structuredContent" not in formatted


def test_cli_stdio_roundtrip_and_audit_mode_over_fake_upstream_subprocess(tmp_path: Path) -> None:
    """End-to-end CLI check of `python -m lu_machinery.ops.sources_layer --tools FILE` over stdio."""
    fake_upstream = tmp_path / "fake_sources.py"
    fake_upstream.write_text(
        """
import json, sys
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if req_id is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "sources", "version": "0"}}
        out = {"jsonrpc": "2.0", "id": req_id, "result": res}
    elif method == "tools/list":
        out = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{
            "name": "search_style_guide",
            "description": "English",
            "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "q"}}, "required": ["query"]},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        }]}}
    elif method == "tools/call":
        q = msg["params"]["arguments"]["query"]
        if q == "ERR":
            out = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": "backend failure"}], "isError": True}}
        else:
            text = '### Result 1\\n- **Headword**: тест\\n- **Text**: Англійське слово English і not found лишаються.'
            out = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": False}}
    else:
        out = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\\n")
    sys.stdout.flush()
""".strip()
        + "\n",
        encoding="utf-8",
    )
    table_file = tmp_path / "tools.json"
    mini_table = {
        "_comment": "TEST TABLE — not for production use",
        "server": "словник",
        "labels": {"Result": "Результат", "Headword": "Заголовне слово", "Text": "Текст", "not found": "не знайдено"},
        "tools": [
            {
                "old_name": "search_style_guide",
                "new_name": "пошук_стилістики",
                "description": "Тестовий опис.",
                "parameters": {"query": {"new_name": "запит", "description": "Тестовий запит."}},
            }
        ],
    }
    table_file.write_text(json.dumps(mini_table, ensure_ascii=False), encoding="utf-8")
    record_file = tmp_path / "calls.jsonl"

    requests = "\n".join(
        json.dumps(m, ensure_ascii=False)
        for m in (
            {"jsonrpc": "2.0", "id": 0, "method": "server/discover", "params": {}},
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "poshuk_stylistyky", "arguments": {"запит": "тест"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "poshuk_stylistyky", "arguments": {"запит": "ERR"}},
            },
        )
    ) + "\n"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "lu_machinery.ops.sources_layer",
            "--tools",
            str(table_file),
            "--record",
            str(record_file),
            "--upstream-cmd",
            sys.executable,
            str(fake_upstream),
        ],
        input=requests,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    replies = [json_depth.loads(line, max_depth=128) for line in proc.stdout.splitlines() if line.strip()]
    assert [r["id"] for r in replies] == [0, 1, 2, 3, 4]
    assert replies[1]["result"]["serverInfo"]["name"] == "slovnyk"
    assert [t["name"] for t in replies[2]["result"]["tools"]] == ["poshuk_stylistyky"]
    answer_text = replies[3]["result"]["content"][0]["text"]
    assert "### Результат 1" in answer_text
    assert "- **Текст**: Англійське слово English і not found лишаються." in answer_text
    assert replies[4]["result"]["isError"] is True
    assert replies[4]["result"]["content"][0]["text"] == "backend failure"

    rec_lines = [json_depth.loads(line, max_depth=128) for line in record_file.read_text(encoding="utf-8").splitlines()]
    assert len(rec_lines) == 2
    assert set(rec_lines[0]["remaining_latin_words"]) == {"English", "found", "not"}
    assert rec_lines[1]["is_error"] is True

    # Also verify --audit-samples via CLI subprocess.
    audit = subprocess.run(
        [
            sys.executable,
            "-m",
            "lu_machinery.ops.sources_layer",
            "--tools",
            str(table_file),
            "--audit-samples",
            "--upstream-cmd",
            sys.executable,
            str(fake_upstream),
        ],
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert "10. [OK] poshuk_stylistyky" in audit.stdout
    assert "English" in audit.stdout


def test_names_cyrillic_exposes_and_records_cyrillic_tool_name() -> None:
    """--names cyrillic exposes Cyrillic tool names, routes calls by them, and records what the agent saw."""
    table = sources_layer.parse_tools_table(
        {
            "server": "словник",
            "tools": [
                {
                    "old_name": "verify_word",
                    "new_name": "перевірити_форми",
                    "description": "Тестовий опис перевірки форм.",
                    "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                    "labels": {"tool": "інструмент"},
                }
            ],
        }
    )
    upstream = _FakeUpstream(
        tools=[
            {
                "name": "verify_word",
                "description": "Old English description",
                "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
            }
        ],
        responses={
            ("verify_word", "хата"): {
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"tool": "verify_word", "word": "хата"})}],
                    "isError": False,
                }
            }
        },
    )
    srv = sources_layer.SourcesLayerServer(table, upstream, names="cyrillic")
    listed = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert listed is not None
    assert [t["name"] for t in listed["result"]["tools"]] == ["перевірити_форми"]

    # Latin wire name is rejected under --names cyrillic; Cyrillic name succeeds.
    bad = srv.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "pereviryty_formy", "arguments": {"слово": "хата"}}}
    )
    assert bad is not None and "error" in bad

    ok = srv.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "перевірити_форми", "arguments": {"слово": "хата"}}}
    )
    assert ok is not None and "result" in ok
    body = json_depth.loads(ok["result"]["content"][0]["text"], max_depth=128)
    assert body["інструмент"] == "перевірити_форми"
    assert srv.records[-1]["tool"] == "перевірити_форми"


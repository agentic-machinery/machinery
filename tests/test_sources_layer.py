"""Tests for lu_machinery.ops.sources_layer (KMU-2010 transliteration, table validation, label/drop/primitive/value transforms, stdio MCP)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.ops import sources_layer

PRODUCT_TREE = Path(__file__).parent / "fixtures" / "product_tree"


def _make_table(
    tools: list[dict[str, Any]],
    *,
    server: str = "словник",
    labels: dict[str, str] | None = None,
    drop: list[str] | None = None,
) -> sources_layer.ToolsTable:
    data: dict[str, Any] = {"server": server, "tools": tools}
    if labels is not None:
        data["labels"] = labels
    if drop is not None:
        data["drop"] = drop
    return sources_layer.parse_tools_table(data)


class _FakeUpstream:
    def __init__(
        self,
        tools: list[dict[str, Any]],
        replies: dict[str, Any],
    ) -> None:
        self._tools = tools
        self._replies = replies
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._tools)

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        reply = self._replies[name]
        if isinstance(reply, Exception):
            raise reply
        return reply(arguments) if callable(reply) else reply

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("словник", "slovnyk"),
        ("перевірити_слово", "pereviryty_slovo"),
        ("Євген Їжак Йордан Юрій Яків", "Yevhen Yizhak Yordan Yurii Yakiv"),
        ("Київ згода Згода ЗГОДА м'ясо під'їзд", "Kyiv zghoda Zghoda ZGHODA miaso pidizd"),
    ],
)
def test_transliterate_uk_2010_follows_kmu_resolution_55(src: str, expected: str) -> None:
    """KMU Resolution No. 55 (2010) handles word-initial є/ї/й/ю/я, зг->zgh, and Cyrillic apostrophes."""
    assert sources_layer.transliterate_uk_2010(src) == expected


def test_table_validation_rejects_numeric_labels_and_oversized_wire_names() -> None:
    """Table validation rejects multi-digit numeric label keys (allowing single-digit VESUM tags) and >64-char Gemini tool names."""
    base_tool = {
        "old_name": "verify_word",
        "new_name": "перевірити_слово",
        "description": "Опис.",
        "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
    }
    tbl = _make_table([{**base_tool, "labels": {"1": "1-ша_ос"}}])
    assert tbl.tools[0].labels["1"] == "1-ша_ос"

    with pytest.raises(ValueError, match="bare numbers"):
        _make_table([base_tool], labels={"2019": "рік"})

    with pytest.raises(ValueError, match="64"):
        _make_table([{**base_tool, "new_name": "дуже_довга_українська_назва_інструмента_що_перевищує_ліміт_символів"}])


def test_tools_list_and_names_modes_expose_only_table_tools_and_record_both_names(tmp_path: Path) -> None:
    """tools/list exposes only table tools/params; latin mode prefixes '<cyrillic>: ' and records both names; cyrillic mode routes by Cyrillic."""
    table = _make_table(
        [
            {
                "old_name": "verify_word",
                "new_name": "перевірити_слово",
                "description": "Перевіряє слово.",
                "parameters": {"word": {"new_name": "слово", "description": "Словоформа."}},
                "labels": {"status": "стан", "ok": "добре"},
            }
        ]
    )
    upstream_tools = [
        {"name": "verify_word", "description": "EN desc", "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}, "hidden": {"type": "boolean"}}, "required": ["word"]}},
        {"name": "unexposed", "description": "secret", "inputSchema": {"type": "object", "properties": {}}},
    ]
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": '{"status": "ok"}'}], "isError": False}}

    rec_path = tmp_path / "rec.jsonl"
    up_lat = _FakeUpstream(upstream_tools, {"verify_word": reply})
    srv_lat = sources_layer.SourcesLayerServer(table, up_lat, record_path=rec_path, names="latin")
    listed = srv_lat.list_exposed_tools()
    assert len(listed) == 1
    assert listed[0]["name"] == "pereviryty_slovo"
    assert listed[0]["description"] == "перевірити_слово: Перевіряє слово."
    assert list(listed[0]["inputSchema"]["properties"]) == ["слово"]

    call_reply = srv_lat.call_exposed_tool("pereviryty_slovo", {"слово": "хата"})
    assert json.loads(call_reply["result"]["content"][0]["text"]) == {"стан": "добре"}
    assert up_lat.calls == [("verify_word", {"word": "хата"})]
    rec = json.loads(rec_path.read_text(encoding="utf-8").splitlines()[0])
    assert rec["cyrillic_name"] == "перевірити_слово" and rec["latin_name"] == "pereviryty_slovo"

    up_cyr = _FakeUpstream(upstream_tools, {"verify_word": reply})
    srv_cyr = sources_layer.SourcesLayerServer(table, up_cyr, names="cyrillic")
    assert srv_cyr.list_exposed_tools()[0]["name"] == "перевірити_слово"
    assert "error" not in srv_cyr.call_exposed_tool("перевірити_слово", {"слово": "хата"})
    assert "error" in srv_cyr.call_exposed_tool("pereviryty_slovo", {"слово": "хата"})


def test_prose_and_json_preserve_dictionary_body_quotes_urls_and_numbers() -> None:
    """Labels replace headings/fields/tags while dictionary body text, quotes, URLs, and numbers stay verbatim."""
    table = _make_table(
        [
            {
                "old_name": "query_sum20",
                "new_name": "тлумачення_сум20",
                "description": "Пошук у СУМ-20.",
                "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                "labels": {"URL": "посилання", "Definition": "Тлумачення", "Found": "Знайдено", "lemma": "лема", "pos": "частина_мови", "noun": "імен"},
            }
        ]
    )
    prose = (
        "Found 2 entries for 'word'\n"
        "**URL**: https://slovnyk.me/dict/newsum/word\n"
        "**Definition**: Found in 1920; quote «Found URL lemma» stays untouched.\n"
        "Next body line with Found and lemma stays untouched.\n"
    )
    out = sources_layer.transform_prose(prose, table.tools[0].labels)
    assert out.startswith("Знайдено 2 entries for 'word'\n")
    assert "**посилання**: https://slovnyk.me/dict/newsum/word\n" in out
    assert "**Тлумачення**: Found in 1920; quote «Found URL lemma» stays untouched.\n" in out
    assert "Next body line with Found and lemma stays untouched.\n" in out


def test_errors_stay_errors_and_never_become_not_found() -> None:
    """JSON-RPC errors, MCP isError results, status=error envelopes, and transport crashes remain errors."""
    table = _make_table(
        [
            {
                "old_name": "verify_word",
                "new_name": "перевірити_слово",
                "description": "Опис.",
                "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                "labels": {"error": "не знайдено", "status": "стан", "not_found": "не знайдено"},
                "drop": ["error", "status", "message"],
            }
        ]
    )
    cases = [
        sources_layer.UpstreamError("pipe broken"),
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "backend error"}},
    ]
    for case in cases:
        srv = sources_layer.SourcesLayerServer(table, _FakeUpstream([], {"verify_word": case}))
        reply = srv.call_exposed_tool("pereviryty_slovo", {"слово": "хата"})
        assert "error" in reply and srv.records[-1]["is_error"] is True

    mcp_err = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": json.dumps({"status": "error", "message": "db down"})}],
            "structuredContent": {"status": "error", "message": "db down"},
        },
    }
    srv = sources_layer.SourcesLayerServer(table, _FakeUpstream([], {"verify_word": mcp_err}))
    reply = srv.call_exposed_tool("pereviryty_slovo", {"слово": "хата"})
    assert reply["result"]["isError"] is True
    assert reply["result"]["structuredContent"] == {"стан": "error", "message": "db down"}
    assert sources_layer.mcp_reply_to_dynamic_tool_response(reply)["success"] is False


def test_parameter_values_translate_schema_inbound_comma_separated_and_outbound_while_protecting_urls() -> None:
    """Per-parameter values map exposes Ukrainian enums, maps single/comma-separated values both ways, and restores values inside longer IDs without altering URLs."""
    table = _make_table(
        [
            {
                "old_name": "search_textbooks",
                "new_name": "пошук_у_підручниках",
                "description": "Пошук.",
                "parameters": {
                    "subject": {
                        "new_name": "предмет",
                        "description": "Предмет.",
                        "values": {"українська мова": "ukrainian", "історія": "history"},
                    },
                    "source_name": {
                        "new_name": "назва_джерела",
                        "description": "Джерело.",
                        "values": {"антоненко-давидович": "antonenko-davydovych"},
                    },
                },
                "labels": {"hits": "збіги", "chunk_id": "мітка", "url": "посилання", "text": "текст"},
            }
        ]
    )
    up_tool = {"name": "search_textbooks", "inputSchema": {"type": "object", "properties": {"subject": {"type": "string", "enum": ["ukrainian", "history"], "default": "ukrainian"}, "source_name": {"type": "string"}}}}
    exposed = sources_layer.build_exposed_tool(up_tool, table.tools[0])
    subj_schema = exposed["inputSchema"]["properties"]["предмет"]
    assert subj_schema["enum"] == ["українська мова", "історія"] and subj_schema["default"] == "українська мова"

    up = _FakeUpstream(
        [up_tool],
        {
            "search_textbooks": {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "query": {"subject": "ukrainian, history"},
                                    "hits": [
                                        {
                                            "chunk_id": "antonenko-davydovych_p165",
                                            "url": "https://example.org/ukrainian/history",
                                            "text": "Body keeps ukrainian verbatim.",
                                        }
                                    ],
                                }
                            ),
                        }
                    ],
                    "isError": False,
                },
            }
        },
    )
    srv = sources_layer.SourcesLayerServer(table, up)
    reply = srv.call_exposed_tool("poshuk_u_pidruchnykakh", {"предмет": "українська мова, історія"})
    assert up.calls == [("search_textbooks", {"subject": "ukrainian, history"})]
    payload = json.loads(reply["result"]["content"][0]["text"])
    assert payload["query"]["предмет"] == "українська мова, історія"
    assert payload["збіги"][0]["мітка"] == "антоненко-давидович_p165"
    assert payload["збіги"][0]["посилання"] == "https://example.org/ukrainian/history"
    assert payload["збіги"][0]["текст"] == "Body keeps ukrainian verbatim."


def test_pron_pos_and_single_letter_or_digit_tags_apply_only_inside_colon_tags() -> None:
    """pron:pos replaces inside colon tag strings while pos stays a field label; 1-letter and digit tags never leak into free prose."""
    labels = {"pos": "частина_мови", "pron:pos": "займ:присв", "m": "чол", "1": "1-ша_ос", "v_naz": "наз"}
    assert sources_layer._replace_colon_tags("pron:pos:m:v_naz:1", labels) == "займ:присв:чол:наз:1-ша_ос"
    prose = "Found 1 match for m\n- мій  |  **pos**: pron  |  **tags**: `pron:pos:m:v_naz`\n"
    out = sources_layer.transform_prose(prose, labels)
    assert out.startswith("Found 1 match for m\n")
    assert "**частина_мови**: pron" in out and "`займ:присв:чол:наз`" in out


def test_drop_table_labels_ambiguous_stress_primitives_and_summary_dedup() -> None:
    """Covers drop (JSON & prose), table-wide labels, ambiguous verify_stress, JSON true/false/null + missing list, and summary_prose dedup."""
    table = _make_table(
        [
            {
                "old_name": "verify_stress",
                "new_name": "перевірити_наголос",
                "description": "Наголос.",
                "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                "labels": {"ambiguous": "неоднозначно", "true": "так"},
                "drop": ["debug_meta"],
            },
            {
                "old_name": "verify_word",
                "new_name": "перевірити_слово",
                "description": "Слово.",
                "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                "labels": {"status": "стан", "disposition": "висновок", "noun": "імен", "v_naz": "наз"},
            },
        ],
        labels={"false": "ні", "result": "результат"},
        drop=["internal_id", "Locator"],
    )
    stress_spec = table.by_old_name["verify_stress"]
    dropped: Counter[str] = Counter()
    missing: Counter[str] = Counter()
    transformed = sources_layer.transform_json_value(
        {
            "status": "error",
            "disposition": "ambiguous",
            "internal_id": "drop-me",
            "result": {"debug_meta": {"nested": 1}, "ok": True, "archaic": False, "note_val": None, "tags": "noun:v_naz"},
            "summary_prose": "Duplicate summary should be dropped.",
        },
        stress_spec,
        dropped_counts=dropped,
        missing_labels=missing,
    )
    assert transformed == {
        "стан": "неоднозначно",
        "висновок": "неоднозначно",
        "результат": {"ok": "так", "archaic": "ні", "note_val": None, "tags": "імен:наз"},
    }
    assert dropped == Counter({"internal_id": 1, "debug_meta": 1})
    assert missing == Counter({"null": 1})

    # Empty result keeps summary_prose.
    kept_summary = sources_layer.transform_json_value(
        {"hits": [], "summary_prose": "Locator: x/1\n**Definition**: Залишити тіло.\nLocator: body-line\n"},
        stress_spec,
    )
    assert "Locator: x/1" not in kept_summary["summary_prose"]
    assert "Locator: body-line" in kept_summary["summary_prose"]


def test_cli_stdio_roundtrip_over_fake_upstream_subprocess(tmp_path: Path) -> None:
    """End-to-end `python -m lu_machinery.ops.sources_layer --tools FILE --upstream-cmd ...` roundtrip over stdio."""
    fake_up = tmp_path / "fake_sources.py"
    fake_up.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    m = json.loads(raw)\n"
        "    mid, meth = m.get('id'), m.get('method')\n"
        "    if mid is None: continue\n"
        "    if meth == 'initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}), flush=True)\n"
        "    elif meth == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':'verify_word','description':'en','inputSchema':{'type':'object','properties':{'word':{'type':'string'}},'required':['word']}}]}}), flush=True)\n"
        "    elif meth == 'tools/call':\n"
        "        w = m['params']['arguments']['word']\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':json.dumps({'status':'ok','word':w}, ensure_ascii=False)}],'isError':False}}), flush=True)\n",
        encoding="utf-8",
    )
    tools_path = tmp_path / "tools.json"
    tools_path.write_text(
        json.dumps(
            {
                "server": "словник",
                "tools": [
                    {
                        "old_name": "verify_word",
                        "new_name": "перевірити_слово",
                        "description": "Перевіряє слово.",
                        "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                        "labels": {"status": "стан", "ok": "добре"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rec_path = tmp_path / "record.jsonl"
    stdin_data = "\n".join(
        json.dumps(m, ensure_ascii=False)
        for m in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pereviryty_slovo", "arguments": {"слово": "хата"}}},
        )
    ) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "lu_machinery.ops.sources_layer", "--tools", str(tools_path), "--record", str(rec_path), "--upstream-cmd", sys.executable, str(fake_up)],
        input=stdin_data,
        text=True,
        capture_output=True,
        timeout=20,
        check=True,
        env={**os.environ, "LU_PRODUCT_ROOT": str(PRODUCT_TREE)},
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(replies) == 3
    assert replies[1]["result"]["tools"][0]["name"] == "pereviryty_slovo"
    assert json.loads(replies[2]["result"]["content"][0]["text"]) == {"стан": "добре", "word": "хата"}
    rec = json.loads(rec_path.read_text(encoding="utf-8").splitlines()[0])
    assert rec["old_tool"] == "verify_word" and rec["remaining_latin_words"] == ["word"]


def test_cut_from_ukrainian_tools_removes_tail_from_first_marker_and_records_count_only(tmp_path: Path) -> None:
    """Ukrainian --tools mode cuts from the earliest cut_from marker to end and records cut_chars without storing cut text."""
    table = _make_table(
        [
            {
                "old_name": "query_slovnyk_me",
                "new_name": "словник_мережевий",
                "description": "Пошук у словнику.",
                "parameters": {
                    "word": {"new_name": "слово", "description": "Слово."},
                    "dict": {"new_name": "словник", "description": "Словник.", "values": {"втс": "vts"}},
                },
                "labels": {"entry for": "заголовне_слово", "URL": "посилання", "Source": "джерело"},
                "cut_from": ["Інший маркер", "Значення в інших словниках"],
            }
        ]
    )
    vts_body = (
        "**Великий тлумачний словник — entry for 'реально'**\n"
        "**URL**: https://slovnyk.me/dict/vts/realno\n"
        "**Source**: slovnyk.me\n\n"
        "реально реа́льно Присл. до реальний 1-3), 5). Джерело: ВТС на Slovnyk.me"
    )
    tail = (
        " Значення в інших словниках реально — РЕА́ЛЬНО. Програма КПРС... "
        "Словник української мови в 11 томах Інший маркер хвіст"
    )
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": vts_body + tail}], "isError": False}}
    rec_path = tmp_path / "uk_rec.jsonl"
    srv = sources_layer.SourcesLayerServer(table, _FakeUpstream([], {"query_slovnyk_me": reply}), record_path=rec_path, names="latin")

    out = srv.call_exposed_tool("slovnyk_merezhevyi", {"слово": "реально", "словник": "втс"})
    text = out["result"]["content"][0]["text"]
    assert "заголовне_слово 'реально'" in text
    assert "Присл. до реальний 1-3), 5). Джерело: ВТС на Slovnyk.me" in text
    assert "Значення в інших словниках" not in text
    assert "11 томах" not in text

    raw_rec_line = rec_path.read_text(encoding="utf-8").splitlines()[0]
    rec = json.loads(raw_rec_line)
    assert rec["cut_chars"] == len(tail)
    assert rec["sum11_outside_cut_reported"] is False
    assert "11 томах" not in raw_rec_line
    assert "Значення в інших словниках" not in raw_rec_line
    assert "КПРС" not in raw_rec_line


def test_cut_from_english_only_tools_removes_tail_without_translating_and_records_count_only(tmp_path: Path) -> None:
    """English --only-tools mode preserves English tool names/labels while cutting cut_from tail and recording cut_chars only."""
    table = _make_table(
        [
            {
                "old_name": "query_slovnyk_me",
                "new_name": "словник_мережевий",
                "description": "Пошук у словнику.",
                "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                "labels": {"entry for": "заголовне_слово", "URL": "посилання"},
                "cut_from": ["Значення в інших словниках"],
            }
        ]
    )
    upstream_tools = [
        {
            "name": "query_slovnyk_me",
            "description": "Live single-query lookup.",
            "inputSchema": {"type": "object", "properties": {"word": {"type": "string"}, "dict": {"type": "string"}}, "required": ["word"]},
        },
        {"name": "other_tool", "description": "Hidden.", "inputSchema": {"type": "object", "properties": {}}},
    ]
    kept_part = "**ВТС — entry for 'синтаксис'**\n**URL**: https://slovnyk.me/dict/vts/s\n\nсинтаксис — розділ граматики."
    tail = " Значення в інших словниках синтаксис — Словник української мови в 11 томах"
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": kept_part + tail}], "isError": False}}

    rec_path = tmp_path / "en_rec.jsonl"
    up = _FakeUpstream(upstream_tools, {"query_slovnyk_me": reply})
    srv = sources_layer.SourcesLayerServer(table, up, record_path=rec_path, only_tools=True)

    listed = srv.list_exposed_tools()
    assert [t["name"] for t in listed] == ["query_slovnyk_me"]
    assert listed[0]["description"] == "Live single-query lookup."

    out = srv.call_exposed_tool("query_slovnyk_me", {"word": "синтаксис", "dict": "vts"})
    assert up.calls == [("query_slovnyk_me", {"word": "синтаксис", "dict": "vts"})]
    text = out["result"]["content"][0]["text"]
    assert text == kept_part
    assert "entry for 'синтаксис'" in text
    assert "11 томах" not in text

    raw_rec_line = rec_path.read_text(encoding="utf-8").splitlines()[0]
    rec = json.loads(raw_rec_line)
    assert rec["tool"] == "query_slovnyk_me"
    assert rec["cut_chars"] == len(tail)
    assert rec["sum11_outside_cut_reported"] is False
    assert "11 томах" not in raw_rec_line


def test_answer_without_cut_from_marker_stays_byte_for_byte_identical() -> None:
    """When no cut_from marker appears in the answer, both English and Ukrainian outputs stay byte-for-byte identical with cut_chars == 0."""
    tool_base = {
        "old_name": "query_slovnyk_me",
        "new_name": "словник_мережевий",
        "description": "Пошук у словнику.",
        "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
        "labels": {"entry for": "заголовне_слово", "URL": "посилання"},
    }
    table_with_cut = _make_table([{**tool_base, "cut_from": ["Значення в інших словниках"]}])
    table_without_cut = _make_table([tool_base])
    raw_text = "**ВТС — entry for 'хата'**\n**URL**: https://slovnyk.me/dict/vts/khata\n\nхата ха́та -и, ж. Житловий будинок.   \n"
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": raw_text}], "isError": False}}

    srv_en = sources_layer.SourcesLayerServer(table_with_cut, _FakeUpstream([], {"query_slovnyk_me": reply}), only_tools=True)
    en_out = srv_en.call_exposed_tool("query_slovnyk_me", {"word": "хата"})
    assert en_out["result"]["content"][0]["text"].encode("utf-8") == raw_text.encode("utf-8")
    assert srv_en.records[-1]["cut_chars"] == 0

    srv_uk_cut = sources_layer.SourcesLayerServer(table_with_cut, _FakeUpstream([], {"query_slovnyk_me": reply}), names="latin")
    srv_uk_plain = sources_layer.SourcesLayerServer(table_without_cut, _FakeUpstream([], {"query_slovnyk_me": reply}), names="latin")
    uk_cut = srv_uk_cut.call_exposed_tool("slovnyk_merezhevyi", {"слово": "хата"})["result"]["content"][0]["text"]
    uk_plain = srv_uk_plain.call_exposed_tool("slovnyk_merezhevyi", {"слово": "хата"})["result"]["content"][0]["text"]
    assert uk_cut.encode("utf-8") == uk_plain.encode("utf-8")
    assert srv_uk_cut.records[-1]["cut_chars"] == 0


def test_sum11_outside_cut_strips_dictionary_list_entry_or_withholds_the_answer() -> None:
    """'11 томах' outside cut_from is removed when standing in a dictionary list (bullet, inline, JSON) and otherwise the answer is withheld and the record says so."""
    table = _make_table(
        [
            {
                "old_name": "query_slovnyk_me",
                "new_name": "словник_мережевий",
                "description": "Пошук.",
                "parameters": {"word": {"new_name": "слово", "description": "Слово."}},
                "labels": {},
            }
        ]
    )

    with pytest.raises(ValueError, match="cut_from"):
        _make_table([{**{"old_name": "a", "new_name": "а", "description": "д", "parameters": {}}, "cut_from": [""]}])

    # 1. Bullet list of dictionaries -> entry dropped, neighbors preserved, not reported as remaining.
    bullet_text = (
        "Доступні словники:\n"
        "- Великий тлумачний словник\n"
        "- Словник української мови в 11 томах\n"
        "- Словник української мови у 20 томах\n"
    )
    srv_bullet = sources_layer.SourcesLayerServer(
        table,
        _FakeUpstream([], {"query_slovnyk_me": {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": bullet_text}], "isError": False}}}),
        only_tools=True,
    )
    res_bullet = srv_bullet.call_exposed_tool("query_slovnyk_me", {"word": "хата"})["result"]["content"][0]["text"]
    assert "11 томах" not in res_bullet
    assert "Великий тлумачний словник" in res_bullet and "у 20 томах" in res_bullet
    assert srv_bullet.records[-1]["cut_chars"] > 0
    assert srv_bullet.records[-1]["sum11_outside_cut_removed"] == 1
    assert srv_bullet.records[-1]["sum11_outside_cut_reported"] is False

    # 2. Inline slovnyk.me list without cut_from -> only the SUM-11 entry dropped.
    inline_text = (
        "здача зда́ча -і, ж. Лишок грошей. Джерело: ВТС на Slovnyk.me "
        "здача — зда́ча іменник Орфографічний словник української мови "
        "здача — ЗДА́ЧА, і, ж. Колг. Укр. Словник української мови в 11 томах "
        "здача — Здача, -чі ж. Словник української мови Грінченка"
    )
    srv_inline = sources_layer.SourcesLayerServer(
        table,
        _FakeUpstream([], {"query_slovnyk_me": {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": inline_text}], "isError": False}}}),
        only_tools=True,
    )
    res_inline = srv_inline.call_exposed_tool("query_slovnyk_me", {"word": "здача"})["result"]["content"][0]["text"]
    assert "11 томах" not in res_inline and "Колг. Укр." not in res_inline
    assert "Лишок грошей." in res_inline and "Словник української мови Грінченка" in res_inline
    assert srv_inline.records[-1]["sum11_outside_cut_reported"] is False

    # 3. Non-list prose naming "11 томах" -> nothing shows which part is its passage, so all of it is withheld.
    prose_text = "У примітці згадано багатотомне видання в 11 томах без переліку джерел."
    srv_prose = sources_layer.SourcesLayerServer(
        table,
        _FakeUpstream([], {"query_slovnyk_me": {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": prose_text}], "isError": False}}}),
        only_tools=True,
    )
    res_prose = srv_prose.call_exposed_tool("query_slovnyk_me", {"word": "том"})["result"]["content"][0]["text"]
    assert res_prose == sources_layer._WITHHELD_TEXT
    assert srv_prose.records[-1]["cut_chars"] == len(prose_text)
    assert srv_prose.records[-1]["sum11_outside_cut_reported"] is True


_PASSAGE = "ЗДАЧА, і, ж. Решта грошей у колгоспній касі."


def _word_table(old_name: str = "query_slovnyk_me", param: str = "word") -> sources_layer.ToolsTable:
    return _make_table(
        [
            {
                "old_name": old_name,
                "new_name": "словник_мережевий",
                "description": "Пошук.",
                "parameters": {param: {"new_name": "слово", "description": "Слово."}},
            }
        ]
    )


def _call_in_mode(result: Any, *, only_tools: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the layer's reply and its record for one upstream *result* in one table mode."""
    upstream = _FakeUpstream([], {"query_slovnyk_me": {"jsonrpc": "2.0", "id": 1, "result": result}})
    srv = sources_layer.SourcesLayerServer(_word_table(), upstream, only_tools=only_tools)
    if only_tools:
        reply = srv.call_exposed_tool("query_slovnyk_me", {"word": "здача"})
    else:
        reply = srv.call_exposed_tool("slovnyk_merezhevyi", {"слово": "здача"})
    return reply, srv.records[-1]


@pytest.mark.parametrize("only_tools", [False, True], ids=["tools", "only-tools"])
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(f"**СУМ-11 — entry**\nverification_authority: false.\n\n{_PASSAGE}", id="heading"),
        pytest.param(f"Словник української мови в 11 томах (СУМ-11)\n{_PASSAGE}\n\nВеликий тлумачний словник\nРешта.", id="heading-between-dictionaries"),
        pytest.param(f"### Result 1\n- Soviet-occupation СУМ-11 (1970–1980)\n- **Contrast excerpt**: {_PASSAGE}\n- словник", id="bullets"),
        pytest.param(f"{_PASSAGE} Словник української мови в 11 томах. Орфографічний словник.", id="sentences"),
        pytest.param(f"{_PASSAGE}; Словник української мови в 11 томах; Орфографічний словник", id="semicolons"),
        pytest.param(f"**URL**: https://slovnyk.me/dict/sum/zdacha\n\n{_PASSAGE}", id="address"),
        pytest.param({"notice": "СУМ-11: contrast only", "definition": _PASSAGE}, id="json-notice-beside-passage"),
        pytest.param({"query": {"dict": "sum"}, "text": _PASSAGE}, id="json-slug-beside-passage"),
        pytest.param({"lines": ["СУМ-11", _PASSAGE]}, id="json-line-before-passage"),
        pytest.param({"sum11": _PASSAGE}, id="json-key"),
    ],
)
def test_passage_of_the_forbidden_dictionary_never_reaches_the_agent(answer: Any, only_tools: bool) -> None:
    """An answer that names the dictionary where its passage cannot be separated is withheld, in text, in JSON and in both channels."""
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    results = [{"content": [{"type": "text", "text": text}]}]
    if not isinstance(answer, str):  # the text channel alone does not say where the passage comes from
        results.append({"content": [{"type": "text", "text": _PASSAGE}], "structuredContent": answer})
    for result in results:
        reply, record = _call_in_mode(result, only_tools=only_tools)
        assert "ЗДАЧА" not in json.dumps(reply, ensure_ascii=False)
        assert sources_layer._WITHHELD_TEXT in json.dumps(reply, ensure_ascii=False)
        assert record["sum11_outside_cut_reported"] is True and record["cut_chars"] > 0


@pytest.mark.parametrize("only_tools", [False, True], ids=["tools", "only-tools"])
@pytest.mark.parametrize("name", [{"dictionary_slug": "sum"}, {"dictionary_label": "Словник української мови в 11 томах (СУМ-11)"}, {"source_id": "sum11"}])
def test_mixed_records_lose_only_the_forbidden_one(name: dict[str, str], only_tools: bool) -> None:
    """A record of the forbidden dictionary goes from both channels, with the summary that repeats it; its neighbour stays."""
    other = {"dictionary_slug": "vts", "text": "здача: решта грошей"}
    envelope = {"hits": [{**name, "text": _PASSAGE}, other], "summary_prose": _PASSAGE}
    for result in (
        {"content": [{"type": "text", "text": json.dumps(envelope, ensure_ascii=False)}]},
        {"content": [{"type": "text", "text": _PASSAGE}], "structuredContent": envelope},
    ):
        reply, record = _call_in_mode(result, only_tools=only_tools)
        assert "ЗДАЧА" not in json.dumps(reply, ensure_ascii=False)
        assert json.loads(reply["result"]["content"][0]["text"]) == {"hits": [other]}
        assert record["sum11_outside_cut_removed"] == 1 and record["sum11_outside_cut_reported"] is False


@pytest.mark.parametrize("name", ["11 томах", "11\u00a0томах", "11-ти томах", "СУМ-11", "сум 11", "СУМ\u201111", "СУМ–11", "СУМ11", "**СУМ**-11", "sum11", "SUM_11", "query_sum11"])
def test_every_spelling_of_the_forbidden_dictionary_is_one_name(name: str) -> None:
    """Each joining sign and both alphabets give the same name, in text, as a JSON value and as a key."""
    assert all(sources_layer.names_sum11(node) for node in (f"Джерело: {name}.", {"a": [name]}, {name: 1}))


@pytest.mark.parametrize("node", ["СУМ-20", "ЕСУМ, том 11", "111 томах", "СУМ-110", "Мене бере сум. 11 травня.", "newsum", {"word": "сум"}, {"dict": "newsum"}])
def test_other_sources_and_the_word_itself_are_not_the_forbidden_dictionary(node: Any) -> None:
    """Allowed dictionaries and the ordinary word for sadness pass."""
    assert not sources_layer.names_sum11(node)


@pytest.mark.parametrize("text_only", [False, True], ids=["structured", "json-text-only"])
@pytest.mark.parametrize("only_tools", [False, True], ids=["tools", "only-tools"])
def test_typed_error_with_a_false_wire_flag_is_an_error_for_both_clients(only_tools: bool, text_only: bool) -> None:
    """A lookup the server calls failed is failed for the MCP client, for Codex and in the record; an ambiguous stress is not."""
    failed = {"status": "error", "error_code": "source_unavailable", "summary_prose": "UNAVAILABLE"}
    ambiguous = {"status": "error", "disposition": "ambiguous"}
    invalid = {"status": "error", "error_code": "invalid_input", "error": "invalid_input: word is required."}
    for payload, is_error in (
        (failed, True),
        (invalid, True),
        ({"error_code": "invalid_input"}, True),
        ({"status": "invalid_input"}, True),
        (ambiguous, False),
        ({"status": "not_found", "hits": []}, False),
        ({"status": "ok"}, False),
    ):
        result: dict[str, Any] = {"content": [{"type": "text", "text": "UNAVAILABLE"}], "structuredContent": payload, "isError": False}
        if text_only:
            result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        reply, record = _call_in_mode(result, only_tools=only_tools)
        assert reply["result"]["isError"] is is_error and record["is_error"] is is_error
        assert sources_layer.mcp_reply_to_dynamic_tool_response(reply)["success"] is not is_error
        assert sources_layer.mcp_reply_to_dynamic_tool_response({"result": result})["success"] is not is_error


@pytest.mark.parametrize("only_tools", [False, True], ids=["tools", "only-tools"])
@pytest.mark.parametrize("result", [{}, {"content": None}, {"content": "текст"}, {"content": [{"type": "text", "text": 7}]}, {"content": [{"type": "image", "data": "x"}]}])
def test_malformed_content_is_a_recorded_error_not_an_empty_answer(result: dict[str, Any], only_tools: bool) -> None:
    """Content that is no list of text items fails the call in the reply, in the record and for Codex."""
    reply, record = _call_in_mode(result, only_tools=only_tools)
    assert "malformed" in reply["error"]["message"] and record["is_error"] is True
    assert sources_layer.mcp_reply_to_dynamic_tool_response(reply)["success"] is False
    assert sources_layer.mcp_reply_to_dynamic_tool_response({"result": result})["success"] is False


def test_table_that_does_not_fit_the_upstream_parameters_is_refused_before_the_tool_is_shown() -> None:
    """A mistyped or left-out required parameter stops tools/list and is named; a left-out optional one does not."""
    schema = {"type": "object", "properties": {"word": {"type": "string"}, "dict": {"type": "string"}}, "required": ["word"]}
    upstream = _FakeUpstream([{"name": "query_slovnyk_me", "inputSchema": schema}], {})
    for param, named in (("wrod", r"query_slovnyk_me.*'wrod'.*'word'"), ("dict", r"query_slovnyk_me.*\[\].*'word'")):
        with pytest.raises(sources_layer.UpstreamError, match=named):
            sources_layer.SourcesLayerServer(_word_table(param=param), upstream).list_exposed_tools()
    listed = sources_layer.SourcesLayerServer(_word_table(), upstream).list_exposed_tools()
    assert listed[0]["inputSchema"]["required"] == ["слово"]


@pytest.mark.parametrize("flag", ["--tools", "--only-tools"])
def test_layer_program_refuses_a_persisting_tool_before_it_starts_the_server(flag: str, tmp_path: Path) -> None:
    """The program that AGY starts checks the table itself, so a table changed after the launcher's check is refused too."""
    started = tmp_path / "started"
    server = tmp_path / "server.py"
    server.write_text(f"open({str(started)!r}, 'w')\n", encoding="utf-8")
    table = tmp_path / "tools.json"
    table.write_text(
        json.dumps({"server": "словник", "tools": [{"old_name": "query_wikipedia", "new_name": "вікі", "description": "Пошук.", "parameters": {}}]}),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "lu_machinery.ops.sources_layer", flag, str(table), "--upstream-cmd", sys.executable, str(server)],
        input='{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\n',
        text=True, capture_output=True, timeout=20, check=False,
        env={**os.environ, "LU_PRODUCT_ROOT": str(PRODUCT_TREE)},
    )
    assert proc.returncode != 0 and "query_wikipedia" in proc.stderr
    assert not started.exists()

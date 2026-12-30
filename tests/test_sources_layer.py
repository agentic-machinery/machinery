"""Tests for lu_machinery.ops.sources_layer (KMU-2010 transliteration, table validation, label/drop/primitive/value transforms, stdio MCP)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.ops import sources_layer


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
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(replies) == 3
    assert replies[1]["result"]["tools"][0]["name"] == "pereviryty_slovo"
    assert json.loads(replies[2]["result"]["content"][0]["text"]) == {"стан": "добре", "word": "хата"}
    rec = json.loads(rec_path.read_text(encoding="utf-8").splitlines()[0])
    assert rec["old_tool"] == "verify_word" and rec["remaining_latin_words"] == ["word"]

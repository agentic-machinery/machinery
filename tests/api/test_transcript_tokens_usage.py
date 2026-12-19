"""Context-size telemetry must follow the last main-model pass (#10476).

Fixtures carry usage numbers only. The incident shape is an assistant message
produced with the advisor tool: its top-level ``usage`` aggregates the executor
iterations, while ``iterations[]`` splits main passes (``message``) from the
advisor's separate pass (``advisor_message``), whose input is not session context.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.api.telemetry import response as telemetry_response
from lu_machinery.api.telemetry import transcript_tokens
from lu_machinery.api.telemetry.transcript_tokens import (
    CompactionEvent,
    parse_claude_compactions,
    parse_transcript_tokens,
    read_context_occupancy,
    usage_input_tokens,
)


def _pass(kind: str, input_tokens: Any, cache_read: Any, cache_creation: Any) -> dict[str, Any]:
    return {
        "type": kind,
        "input_tokens": input_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation,
        "output_tokens": 999,
        "cache_creation": {"ephemeral_5m_input_tokens": 777, "ephemeral_1h_input_tokens": 555},
    }


def _incident_usage() -> dict[str, Any]:
    return {
        "input_tokens": 4,
        "cache_read_input_tokens": 1172621,
        "cache_creation_input_tokens": 3325,
        "output_tokens": 4321,
        "iterations": [
            _pass("message", 2, 586222, 177),
            _pass("advisor_message", 593221, 0, 0),
            _pass("message", 2, 586399, 3148),
        ],
    }


def _write_transcript(path: Path, usages: list[dict[str, Any]]) -> Path:
    lines = [json.dumps({"type": "assistant", "message": {"usage": usage}}) for usage in usages]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_advisor_incident_reports_final_main_pass() -> None:
    assert usage_input_tokens(_incident_usage()) == 589549


@pytest.mark.parametrize("iterations", [None, []])
def test_absent_or_empty_iterations_keep_additive_sum(iterations: list[Any] | None) -> None:
    usage: dict[str, Any] = {
        "input_tokens": 6,
        "cache_read_input_tokens": 70000,
        "cache_creation_input_tokens": 7340,
    }
    if iterations is not None:
        usage["iterations"] = iterations
    assert usage_input_tokens(usage) == 77346


def test_only_advisor_entries_fall_back_to_top_level_sum() -> None:
    usage = {
        "input_tokens": 5,
        "cache_read_input_tokens": 24000,
        "cache_creation_input_tokens": 927,
        "iterations": [_pass("advisor_message", 593221, 0, 0)],
    }
    assert usage_input_tokens(usage) == 24932


def test_null_and_missing_fields_count_as_zero() -> None:
    usage = {
        "input_tokens": 4,
        "iterations": [
            _pass("message", 2, 500, 10),
            {"type": "message", "input_tokens": None, "cache_read_input_tokens": 1200},
        ],
    }
    assert usage_input_tokens(usage) == 1200


def test_non_numeric_garbage_does_not_raise() -> None:
    usage = {
        "input_tokens": "abc",
        "cache_read_input_tokens": 100,
        "iterations": [
            "not-a-dict",
            {
                "type": "message",
                "input_tokens": "abc",
                "cache_read_input_tokens": [1],
                "cache_creation_input_tokens": 25,
            },
        ],
    }
    assert usage_input_tokens(usage) == 25
    assert usage_input_tokens({"input_tokens": {"x": 1}, "cache_read_input_tokens": 100}) == 100


def test_output_and_cache_creation_breakdown_are_never_added() -> None:
    usage = {
        "input_tokens": 1,
        "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 3,
        "output_tokens": 10000,
        "cache_creation": {"ephemeral_5m_input_tokens": 3},
    }
    assert usage_input_tokens(usage) == 6


def test_parse_transcript_tokens_follows_rule_for_tokens_and_prev(tmp_path: Path) -> None:
    first = {
        "input_tokens": 6,
        "cache_read_input_tokens": 70000,
        "cache_creation_input_tokens": 7340,
    }
    path = _write_transcript(tmp_path / "session.jsonl", [first, _incident_usage()])

    telemetry = parse_transcript_tokens(path)

    assert telemetry is not None
    assert telemetry.tokens == 589549
    assert telemetry.prev_tokens == 77346
    assert telemetry.turn == 2


# --- current occupancy of the three coordinator harnesses (#2952) ---------------------------------------------------

NOW = 1_797_600_000.0
THREAD = "019b2f00-1111-7222-8333-444455556666"


def _at(age_s: float = 0) -> str:
    return datetime.fromtimestamp(NOW - age_s, UTC).isoformat().replace("+00:00", "Z")


def _claude(tokens: int, *, age_s: float = 0, session: str = "s1", **extra: Any) -> dict[str, Any]:
    usage = {"input_tokens": 156, "cache_creation_input_tokens": 10_636, "cache_read_input_tokens": tokens - 10_792,
             "output_tokens": 3, "iterations": []}
    return {"type": "assistant", "parent_tool_use_id": None, "session_id": session, "timestamp": _at(age_s),
            "message": {"model": "claude-opus-5-5", "usage": usage}, **extra}


def _codex_meta(thread: str = THREAD) -> dict[str, Any]:
    return {"type": "session_meta", "timestamp": _at(900), "payload": {"id": thread}}


def _codex(tokens: Any, *, age_s: float = 0, window: Any = 500_000) -> dict[str, Any]:
    info = {"last_token_usage": {"input_tokens": tokens, "cached_input_tokens": 1, "output_tokens": 9},
            "total_token_usage": {"input_tokens": 310_000_000}, "model_context_window": window}
    return {"type": "event_msg", "timestamp": _at(age_s), "payload": {"type": "token_count", "info": info}}


def _agy_usage(fresh: Any, cached: Any) -> dict[str, Any]:
    return {"input_tokens": fresh, "output_tokens": 92, "thinking_tokens": 43, "cache_read_tokens": cached,
            "total_tokens": 1}


def _agy(fresh: Any, cached: Any, *, conversation: str = "c1") -> dict[str, Any]:
    return {"event": "step_update", "step_update": {"conversation_id": conversation, "step_index": 1, "state": "DONE",
                                                    "step_type": "agent_response", "usage": _agy_usage(fresh, cached)}}


AGY_INIT = {"event": "init", "conversation_id": "c1", "init": {"model": "gemini-4-neon-high"}}


def _stream(path: Path, *events: Any, tail: str = "") -> Path:
    lines = [event if isinstance(event, str) else json.dumps(event) for event in events]
    path.write_text("".join(line + "\n" for line in lines) + tail, encoding="utf-8")
    os.utime(path, (NOW, NOW))
    return path


def _read(path: Path, harness: str, **kwargs: Any) -> tuple[int | None, str | None]:
    reading = read_context_occupancy(path, harness, now=NOW, **kwargs)
    return reading.tokens, reading.reason


def test_each_harness_reports_its_latest_request_never_a_cumulative_total(tmp_path: Path) -> None:
    """Defect class: cumulative input tokens, or a subagent's context, is read as current occupancy."""
    claude = _stream(tmp_path / "claude", _claude(120_000), _claude(204_000),
                     _claude(900_000, parent_tool_use_id="toolu_1"), _claude(800_000, isSidechain=True),
                     {"type": "result", "usage": {"input_tokens": 9_000_000}})
    codex = _stream(tmp_path / "codex", _codex_meta(), _codex(100_000), _codex(425_043),
                    {"type": "event_msg", "payload": {"type": "token_count", "info": None}})
    # The counters of a live AGY 1.6.0 run: input excludes cache reads, and the result sums all four requests.
    agy = _stream(tmp_path / "agy", AGY_INIT, _agy(9252, 0), _agy(14714, 9253), _agy(14609, 23965), _agy(44453, 9070),
                  _agy(700_000, 0, conversation="subagent"),
                  {"event": "result", "result": {"status": "SUCCESS", "usage": _agy_usage(83028, 42288)}})
    assert _read(claude, "claude") == (204_000, None)
    assert _read(codex, "codex", session_id=THREAD) == (425_043, None)
    assert _read(agy, "agy") == (53_523, None)


@pytest.mark.parametrize(("harness", "events", "reason"), [
    ("claude", [], "no_sample"),
    ("claude", [_claude(204_000, age_s=301)], "stale_sample"),
    ("claude", [_claude(204_000, age_s=-120)], "undated_sample"),
    ("claude", [_claude(204_000, timestamp=None)], "undated_sample"),
    ("claude", [_claude(204_000), _claude(205_000, session="s2")], "ambiguous_session"),
    ("claude", [_claude(204_000), {"type": "system", "subtype": "compact_boundary"}], "compacted_since_sample"),
    ("claude", [_claude(204_000), "{broken"], "unreadable_record"),
    ("codex", [_codex_meta(), _codex(204_000, age_s=301)], "stale_sample"),
    ("codex", [_codex_meta(), _codex(204_000), {"type": "compacted"}], "compacted_since_sample"),
    ("codex", [_codex_meta(), _codex(204_000), _codex(None)], "ambiguous_sample"),
    ("codex", [_codex_meta(), _codex(0)], "ambiguous_sample"),
    ("codex", [_codex_meta(), _codex(600_000)], "ambiguous_sample"),
    ("codex", [_codex_meta("other"), _codex(204_000)], "ambiguous_session"),
    ("codex", [_codex(204_000)], "ambiguous_session"),
    ("agy", [AGY_INIT, {"event": "result", "result": {"usage": _agy_usage(900_000, 0)}}], "no_sample"),
    ("agy", [AGY_INIT, _agy(204_000, None)], "ambiguous_sample"),
    ("agy", [_agy(204_000, 0)], "ambiguous_session"),
    ("cursor", [_claude(204_000)], "unsupported_harness"),
])
def test_unknown_stale_and_ambiguous_samples_stay_named_unknowns(tmp_path: Path, harness, events, reason) -> None:
    """Defect class: a missing, old or contradictory measurement reads as zero or as a usable size."""
    session = {"session_id": THREAD} if harness == "codex" else {}
    assert _read(_stream(tmp_path / "stream", *events), harness, **session) == (None, reason)


def test_a_missing_stream_a_silent_agy_stream_and_a_half_written_record(tmp_path: Path) -> None:
    """Defect class: an absent file raises, an idle AGY stream counts as fresh, or a partial line hides the reading."""
    assert _read(tmp_path / "absent", "claude") == (None, "transcript_unavailable")
    agy = _stream(tmp_path / "agy", AGY_INIT, _agy(150_000, 60_000))
    assert _read(agy, "agy") == (210_000, None)
    assert read_context_occupancy(agy, "agy", now=NOW + 301).reason == "stale_sample"
    assert _read(_stream(tmp_path / "claude", _claude(204_000), tail='{"type": "assis'), "claude") == (204_000, None)


def _agy_tx(
    fresh: Any,
    cached: Any,
    *,
    age_s: float | None = 0,
    status: str = "DONE",
    source: str = "MODEL",
    kind: str = "PLANNER_RESPONSE",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "step_index": 12,
        "source": source,
        "type": kind,
        "status": status,
        "input_tokens": fresh,
        "cache_read_tokens": cached,
        "output_tokens": 500,
    }
    if age_s is not None:
        row["created_at"] = _at(age_s)
    return row


def test_agy_native_transcript_reads_fresh_planner_usage_and_fails_closed_on_bad_samples(tmp_path: Path) -> None:
    """Defect class: native AGY transcript ignores created_at staleness, reads non-DONE/corrupt entries, or drops fresh occupancy (#2952)."""
    cid = "de400f7f-1b7d-480c-87f0-9e24ca1ba3fd"
    fresh = _stream(
        tmp_path / "fresh.jsonl",
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": _at(60)},
        _agy_tx(10_000, 120_000, age_s=45),
        {"step_index": 13, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": _at(20)},
        _agy_tx(5_000, 200_000, age_s=5),
        _agy_tx(999_999, 0, age_s=1, status="ACTIVE"),
        tail='{"step_index": 15, "type": "PLANNER_',
    )
    # Even if file mtime is 15 minutes old, created_at inside the record dates the measurement accurately.
    os.utime(fresh, (NOW - 900, NOW - 900))
    reading = read_context_occupancy(fresh, "agy_transcript", session_id=cid, now=NOW)
    assert (reading.tokens, reading.reason, reading.prev_tokens, reading.samples) == (205_000, None, 130_000, 2)

    assert _read(fresh, "agy_transcript", session_id=None) == (None, "ambiguous_session")
    assert _read(fresh, "agy_transcript", session_id="../escape") == (None, "ambiguous_session")
    assert _read(_stream(tmp_path / "stale.jsonl", _agy_tx(5_000, 200_000, age_s=301)), "agy_transcript", session_id=cid) == (None, "stale_sample")
    assert _read(_stream(tmp_path / "future.jsonl", _agy_tx(5_000, 200_000, age_s=-120)), "agy_transcript", session_id=cid) == (None, "undated_sample")
    assert _read(_stream(tmp_path / "undated.jsonl", _agy_tx(5_000, 200_000, age_s=None)), "agy_transcript", session_id=cid) == (None, "undated_sample")
    assert _read(_stream(tmp_path / "badtok.jsonl", _agy_tx(5_000, None, age_s=5)), "agy_transcript", session_id=cid) == (None, "ambiguous_sample")
    assert _read(_stream(tmp_path / "zero.jsonl", _agy_tx(0, 0, age_s=5)), "agy_transcript", session_id=cid) == (None, "ambiguous_sample")
    assert _read(_stream(tmp_path / "corrupt.jsonl", _agy_tx(5_000, 200_000, age_s=5), "{broken"), "agy_transcript", session_id=cid) == (None, "unreadable_record")
    assert _read(_stream(tmp_path / "empty.jsonl", {"step_index": 0, "type": "USER_INPUT", "status": "DONE"}), "agy_transcript", session_id=cid) == (None, "no_sample")


def test_agy_real_recorded_transcript_fixtures_without_usage_return_no_sample_not_ambiguous(tmp_path: Path) -> None:
    """Defect class (F1): real AGY transcripts without token fields report ambiguous_sample and block stdout fallback (#2952)."""
    cid = "de400f7f-1b7d-480c-87f0-9e24ca1ba3fd"
    fixtures_dir = Path(__file__).resolve().parents[1] / "fixtures" / "agy"
    for name in (
        "verify_words_transcript.jsonl",
        "background_task_finished_transcript.jsonl",
        "background_task_write_canary_01a753b2-d67a-4b03-99cc-358e6493e70b.jsonl",
    ):
        assert _read(fixtures_dir / name, "agy_transcript", session_id=cid) == (None, "no_sample")

    # Nested usage dicts on PLANNER_RESPONSE parse cleanly; malformed usage fails closed as ambiguous_sample.
    nested = _stream(
        tmp_path / "nested.jsonl",
        {
            "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _at(5), "usage": {"input_tokens": 5_000, "cache_read_tokens": 200_000},
        },
    )
    assert _read(nested, "agy_transcript", session_id=cid) == (205_000, None)
    bad_nested = _stream(
        tmp_path / "bad-nested.jsonl",
        {
            "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": _at(5), "usage": "corrupt",
        },
    )
    assert _read(bad_nested, "agy_transcript", session_id=cid) == (None, "ambiguous_sample")


def test_agy_transcript_rejects_symlinks_at_leaf_and_intermediate_components(tmp_path: Path) -> None:
    """Defect class (F4): symlinked AGY transcript or ancestor dir is followed instead of failing closed (#2952)."""
    cid = "de400f7f-1b7d-480c-87f0-9e24ca1ba3fd"
    real_tx = _stream(tmp_path / "outside.jsonl", _agy_tx(5_000, 200_000, age_s=5))

    # Direct read_context_occupancy refuses leaf symlink and symlinked parent directory.
    leaf_link = tmp_path / "leaf-link.jsonl"
    leaf_link.symlink_to(real_tx)
    assert _read(leaf_link, "agy_transcript", session_id=cid) == (None, "transcript_unavailable")

    real_dir = tmp_path / "real-dir"
    real_dir.mkdir()
    _stream(real_dir / "transcript.jsonl", _agy_tx(5_000, 200_000, age_s=5))
    dir_link = tmp_path / "dir-link"
    dir_link.symlink_to(real_dir)
    assert _read(dir_link / "transcript.jsonl", "agy_transcript", session_id=cid) == (None, "transcript_unavailable")

    # Absent transcript below home returns None (safe to fall back to stdout.log).
    home_absent = tmp_path / "home-absent"
    home_absent.mkdir()
    assert transcript_tokens.read_agy_transcript_occupancy(
        cid, home_absent / ".gemini" / "antigravity-cli", trusted_root=home_absent, now=NOW,
    ) is None

    # Leaf symlink below state_dir fails closed as transcript_unavailable (NOT None).
    home_leaf = tmp_path / "home-leaf"
    logs_dir = home_leaf / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "transcript.jsonl").symlink_to(real_tx)
    leaf_reading = transcript_tokens.read_agy_transcript_occupancy(
        cid, home_leaf / ".gemini" / "antigravity-cli", trusted_root=home_leaf, now=NOW,
    )
    assert leaf_reading == transcript_tokens.ContextOccupancy(None, "transcript_unavailable")

    # Intermediate component symlink (logs -> external dir) also fails closed as transcript_unavailable.
    home_mid = tmp_path / "home-mid"
    sysgen = home_mid / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated"
    sysgen.mkdir(parents=True)
    (sysgen / "logs").symlink_to(real_dir)
    mid_reading = transcript_tokens.read_agy_transcript_occupancy(
        cid, home_mid / ".gemini" / "antigravity-cli", trusted_root=home_mid, now=NOW,
    )
    assert mid_reading == transcript_tokens.ContextOccupancy(None, "transcript_unavailable")

    # Symlinked state_dir (antigravity-cli -> external dir) also fails closed.
    home_state = tmp_path / "home-state"
    (home_state / ".gemini").mkdir(parents=True)
    ext_state = tmp_path / "ext-state"
    ext_logs = ext_state / "brain" / cid / ".system_generated" / "logs"
    ext_logs.mkdir(parents=True)
    _stream(ext_logs / "transcript.jsonl", _agy_tx(5_000, 200_000, age_s=5))
    (home_state / ".gemini" / "antigravity-cli").symlink_to(ext_state)
    state_reading = transcript_tokens.read_agy_transcript_occupancy(
        cid, home_state / ".gemini" / "antigravity-cli", trusted_root=home_state, now=NOW,
    )
    assert state_reading == transcript_tokens.ContextOccupancy(None, "transcript_unavailable")


def test_a_codex_session_reports_context_through_monitor_telemetry(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a live Sol session's context is unknown because only Claude transcripts are read (#2952)."""
    home = tmp_path / "codex-home"
    rollout = home / "sessions/2026/12/18" / f"rollout-2026-12-18T00-00-00-{THREAD}.jsonl"
    rollout.parent.mkdir(parents=True)
    _stream(rollout, _codex_meta(), _codex(410_000), _codex(425_043))
    monkeypatch.setattr(transcript_tokens, "subscription_homes", lambda: (home,))
    monkeypatch.setattr(transcript_tokens, "canonical_state_root", lambda _root: tmp_path)
    monkeypatch.setattr(transcript_tokens.time, "time", lambda: NOW)
    monkeypatch.setattr(telemetry_response, "state_root", lambda: tmp_path)
    monkeypatch.setattr(telemetry_response.config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(telemetry_response, "_notebook_presence_payload", lambda _session: None)

    payload = telemetry_response.build_telemetry_payload(THREAD, force=True)
    assert payload is not None
    assert (payload["ctx"], payload["prev_ctx"], payload["caller_match"]) == (425_043, 410_000, True)

    monkeypatch.setattr(transcript_tokens.time, "time", lambda: NOW + 301)
    stale = telemetry_response.build_telemetry_payload(THREAD, force=True)
    assert stale is not None
    assert (stale["ctx"], stale["reason"]) == (None, "context-stale-sample")
    absent = telemetry_response.build_telemetry_payload("no-such-session", force=True)
    assert absent is not None
    assert (absent["ctx"], absent["reason"]) == (None, "session-transcript-not-found")


def test_parse_claude_compactions_captures_pre_tokens_and_first_post_compact_base_with_cache_creation(
    tmp_path: Path,
) -> None:
    """Defect class: post-compaction base drops cache_creation tokens, uses postTokens, or picks a later/sidechain turn."""
    transcript = _stream(
        tmp_path / "compacted.jsonl",
        _claude(350_000, session="s1"),
        {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": "s1",
            "timestamp": _at(30),
            "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
        },
        # Sidechain, subagent, foreign-session, and zero-usage synthetic messages must be ignored.
        _claude(90_000, session="s1", isSidechain=True),
        _claude(95_000, session="s1", parent_tool_use_id="toolu_sub"),
        _claude(99_000, session="other-session"),
        {"type": "assistant", "sessionId": "s1", "parent_tool_use_id": None, "message": {"usage": {"input_tokens": 0}}},
        {
            "type": "assistant",
            "sessionId": "s1",
            "parent_tool_use_id": None,
            "timestamp": _at(20),
            "message": {
                "usage": {
                    "input_tokens": 1_200,
                    "cache_creation_input_tokens": 98_673,
                    "cache_read_input_tokens": 20_000,
                    "output_tokens": 800,
                }
            },
        },
        # Subsequent turn after compaction must not overwrite the first post-compaction base size.
        _claude(155_000, age_s=10, session="s1"),
    )

    summary = parse_claude_compactions(transcript, session_id="s1")
    assert summary is not None
    assert summary.compaction_count == 1
    assert summary.last_pre_tokens == 367_084
    assert summary.last_post_tokens == 46_688
    assert summary.last_post_compact_base_tokens == 119_873
    assert summary.history == (
        CompactionEvent(
            pre_tokens=367_084,
            post_tokens=46_688,
            post_compact_base_tokens=119_873,
            trigger="auto",
            timestamp=_at(30),
        ),
    )

    telemetry = parse_transcript_tokens(transcript)
    assert telemetry is not None
    assert telemetry.tokens == 155_000
    assert telemetry.compaction_count == 1
    assert telemetry.last_compact_pre_tokens == 367_084
    assert telemetry.last_compact_post_tokens == 46_688
    assert telemetry.last_post_compact_base_tokens == 119_873


def test_parse_claude_compactions_keeps_missing_post_request_and_metadata_explicit_null(
    tmp_path: Path,
) -> None:
    """Defect class: absent post-compaction request or malformed compactMetadata fabricates a numeric base or count."""
    pending = _stream(
        tmp_path / "pending.jsonl",
        _claude(340_000, session="s1"),
        {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": "s1",
            "timestamp": _at(20),
            "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
        },
    )
    pending_summary = parse_claude_compactions(pending, session_id="s1")
    assert pending_summary is not None
    assert pending_summary.compaction_count == 1
    assert pending_summary.last_pre_tokens == 367_084
    assert pending_summary.last_post_tokens == 46_688
    assert pending_summary.last_post_compact_base_tokens is None

    multi = _stream(
        tmp_path / "multi.jsonl",
        {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": "s1",
            "timestamp": _at(40),
            "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
        },
        _claude(119_873, age_s=35, session="s1"),
        {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": "s1",
            "timestamp": _at(10),
            "compactMetadata": None,
        },
    )
    multi_summary = parse_claude_compactions(multi, session_id="s1")
    assert multi_summary is not None
    assert multi_summary.compaction_count == 2
    assert multi_summary.history[0].post_compact_base_tokens == 119_873
    assert multi_summary.history[1].pre_tokens is None
    assert multi_summary.history[1].post_tokens is None
    assert multi_summary.history[1].post_compact_base_tokens is None
    assert multi_summary.last_post_compact_base_tokens is None

    assert parse_claude_compactions(tmp_path / "missing.jsonl") is None

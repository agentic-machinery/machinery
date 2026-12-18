from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lu_machinery.lib.session_record import (
    SCHEMA_VERSION,
    SessionRecordError,
    append_to_env_file,
    canonical_state_root,
    get_record_path,
    read_record,
    sync_compaction_telemetry,
    update_session,
    validate_session_id,
    validate_transcript_path,
    write_record,
)
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots as configured_roots

CURRENT_SOL = current_sol()


def test_canonical_state_root_uses_explicit_state_directory(configured_roots, tmp_path, monkeypatch) -> None:
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("LU_STATE_ROOT", str(state))

    assert canonical_state_root(configured_roots.primary) == state


@pytest.mark.parametrize("session_id", ["abc-123", "thread_name", "A" * 128])
def test_validate_session_id_accepts_bounded_safe_identifiers(session_id: str) -> None:
    assert validate_session_id(session_id)


@pytest.mark.parametrize("session_id", ["", "../other", "has space", "A" * 129])
def test_validate_session_id_rejects_unsafe_identifiers(session_id: str) -> None:
    assert not validate_session_id(session_id)


def test_validate_transcript_path_requires_absolute_non_traversing_path() -> None:
    assert validate_transcript_path("/tmp/claude/session.jsonl")
    assert not validate_transcript_path("relative/session.jsonl")
    assert not validate_transcript_path("/tmp/../secret.jsonl")
    assert not validate_transcript_path("/tmp/bad\x00name.jsonl")


def test_update_session_writes_private_atomic_sol_record(tmp_path: Path) -> None:
    transcript = tmp_path / "Claude Sessions" / "sol.jsonl"
    record = update_session(
        "sol-session",
        transcript_path=os.fspath(transcript),
        source="startup",
        observed_model=CURRENT_SOL,
        agent_type="infra-orchestrator",
        profile_id="sol_lead",
        provenance="session-start",
        transcript_path_provenance="session-start.transcript_path",
        observed_model_provenance="session-start.model",
        state_root=tmp_path,
    )
    path = get_record_path("sol-session", state_root=tmp_path)

    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert not list(path.parent.glob("*.tmp"))
    assert record["effective_profile_id"] == "sol_lead"
    assert record["effective_context_window_tokens"] == 272_000
    assert record["auto_compact_capacity_tokens"] == 258_400
    assert record["rollover_mode"] == "continuation"
    assert record["actual_context_window_tokens"] == 272_000
    assert record["actual_context_window_provenance"] == "declared-profile"
    assert record["transcript_path"] == os.fspath(transcript)
    assert record["transcript_path_provenance"] == "session-start.transcript_path"
    assert record["observed_model_provenance"] == "session-start.model"
    assert record["created_at"].endswith("Z") and "+00:00Z" not in record["created_at"]
    assert read_record("sol-session", state_root=tmp_path) == record


def test_observed_statusline_window_wins_and_records_mismatch(tmp_path: Path) -> None:
    update_session(
        "native-session",
        observed_model="claude-opus-4-8",
        profile_id="native_claude",
        provenance="session-start",
        state_root=tmp_path,
    )
    record = update_session(
        "native-session",
        observed_context_window=900_000,
        provenance="statusline",
        observed_context_window_provenance="statusline.context_window.context_window_size",
        state_root=tmp_path,
    )

    assert record["expected_context_window_tokens"] == 1_000_000
    assert record["rollover_mode"] == "operator_restart"
    assert record["rollover_warning_percentages"] == [25.0, 30.0, 35.0]
    assert record["observed_context_window_tokens"] == 900_000
    assert record["actual_context_window_tokens"] == 900_000
    assert record["actual_context_window_provenance"].startswith("statusline.")
    assert record["window_mismatch"]
    assert not record["model_mismatch"]
    assert "observed_context_used_tokens" not in record

    # A status-line usage of 0 is a real observation that replaces the older figure.
    for used in (410_000, 0):
        before = int(time.time())
        record = update_session("native-session", observed_context_used=used, provenance="statusline", state_root=tmp_path)
        assert record["observed_context_used_tokens"] == used
        assert before <= record["observed_context_used_at_epoch"] <= int(time.time())
    for bad in (-1, True, 1.5):
        with pytest.raises(SessionRecordError, match="non-negative integer"):
            update_session("native-session", observed_context_used=bad, state_root=tmp_path)  # type: ignore[arg-type]


def test_missing_or_mismatched_route_fails_closed(tmp_path: Path) -> None:
    missing = update_session(
        "missing-route",
        observed_model="gpt-5.6-sol",
        provenance="session-start",
        state_root=tmp_path,
    )
    mismatch = update_session(
        "mismatch-route",
        observed_model="gpt-5.6-sol",
        profile_id="native_claude",
        provenance="session-start",
        state_root=tmp_path,
    )

    assert missing["effective_profile_id"] == "fallback"
    assert missing["actual_context_window_tokens"] is None
    assert missing["actual_context_window_provenance"] == "unavailable"
    assert mismatch["effective_profile_id"] == "fallback"
    assert mismatch["expected_context_window_tokens"] == 1_000_000
    assert mismatch["effective_context_window_tokens"] == 0
    assert mismatch["rollover_mode"] == "continuation"
    assert mismatch["actual_context_window_tokens"] is None
    assert mismatch["model_mismatch"]


def test_corrupt_record_is_loud_instead_of_treated_as_missing(tmp_path: Path) -> None:
    path = get_record_path("broken", state_root=tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{not-json", encoding="utf-8")

    with pytest.raises(SessionRecordError, match="cannot read session record"):
        read_record("broken", state_root=tmp_path)


def test_record_writer_rejects_unapproved_secret_bearing_fields(tmp_path: Path) -> None:
    record = update_session(
        "safe-record",
        profile_id="sol_lead",
        provenance="launcher",
        state_root=tmp_path,
    )
    record["authorization"] = "must-not-persist"

    with pytest.raises(SessionRecordError, match="unsupported fields: authorization"):
        write_record("safe-record", record, state_root=tmp_path)


def test_env_file_exports_are_shell_safe_and_project_private(tmp_path: Path) -> None:
    transcript = tmp_path / "session's transcript.jsonl"
    record = update_session(
        "quoted-session",
        transcript_path=os.fspath(transcript),
        observed_model=CURRENT_SOL,
        profile_id="sol_lead",
        provenance="session-start",
        state_root=tmp_path,
    )
    env_file = tmp_path / "claude-env.sh"
    env_file.touch()
    append_to_env_file(record, env_file=env_file, state_root=tmp_path)
    contents = env_file.read_text(encoding="utf-8")

    assert "CLAUDE_SESSION_" not in contents
    assert "LEARN_UKRAINIAN_SESSION_ID" in contents
    assert "ANTHROPIC" not in contents
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -eu; source "$1"; printf "%s\\n%s\\n" '
            '"$LEARN_UKRAINIAN_SESSION_ID" "$LEARN_UKRAINIAN_TRANSCRIPT_PATH"',
            "_",
            os.fspath(env_file),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30
    )
    assert result.stdout.splitlines() == ["quoted-session", os.fspath(transcript.resolve())]


def test_cli_round_trip_uses_explicit_state_root(tmp_path: Path) -> None:
    update = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "lu_machinery.lib.session_record",
            "--state-root",
            os.fspath(tmp_path),
            "update",
            "--session-id",
            "cli-session",
            "--profile-id",
            "sol_lead",
            "--observed-model",
            CURRENT_SOL,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30
    )
    get = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "lu_machinery.lib.session_record",
            "--state-root",
            os.fspath(tmp_path),
            "get",
            "--session-id",
            "cli-session",
            "--field",
            "actual_context_window_tokens",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30
    )

    assert json.loads(update.stdout)["effective_profile_id"] == "sol_lead"
    assert get.stdout.strip() == "272000"


def test_write_record_refuses_symlinked_sessions_dir(tmp_path: Path) -> None:
    """F001 round 2 (#5896): a planted symlink at .agent/sessions must refuse
    record writes instead of following it outside the state root."""
    outside = tmp_path / "outside"
    outside.mkdir()
    state_root = tmp_path / "root"
    (state_root / ".agent").mkdir(parents=True)
    (state_root / ".agent" / "sessions").symlink_to(outside)

    record = {
        "schema_version": SCHEMA_VERSION,
        "session_id": "sym-refuse",
    }
    with pytest.raises(SessionRecordError, match="symlink"):
        write_record("sym-refuse", record, state_root=state_root)
    assert list(outside.iterdir()) == []


def test_read_record_refuses_symlinked_entry(tmp_path: Path) -> None:
    """A symlinked record entry must refuse reads."""
    state_root = tmp_path / "root"
    sessions = state_root / ".agent" / "sessions"
    sessions.mkdir(parents=True)
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (sessions / "sym-entry.json").symlink_to(target)

    with pytest.raises(SessionRecordError, match="regular file"):
        read_record("sym-entry", state_root=state_root)


def test_write_record_refuses_symlinked_agent_parent(tmp_path: Path) -> None:
    """F001 round 4 (#5896): a symlink at .agent ITSELF (not just sessions)
    must refuse record writes — every path component is opened no-follow."""
    outside = tmp_path / "outside"
    (outside / "sessions").mkdir(parents=True)
    state_root = tmp_path / "root"
    state_root.mkdir()
    (state_root / ".agent").symlink_to(outside)

    record = {
        "schema_version": SCHEMA_VERSION,
        "session_id": "sym-agent",
    }
    with pytest.raises(SessionRecordError, match="symlink"):
        write_record("sym-agent", record, state_root=state_root)
    assert list((outside / "sessions").iterdir()) == []


def test_session_record_persists_ordered_compaction_history_and_null_until_first_post_request(
    tmp_path: Path,
) -> None:
    """Defect class: session record loses compaction history order or fabricates a base before the post-compact request."""
    transcript = tmp_path / "transcripts" / "claude-compact.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {
                "type": "system",
                "subtype": "compact_boundary",
                "sessionId": "claude-compact",
                "timestamp": "2026-12-18T17:00:00Z",
                "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    pending = update_session(
        "claude-compact",
        transcript_path=os.fspath(transcript),
        observed_model="claude-opus-5-5",
        profile_id="native_claude",
        provenance="session-start",
        state_root=tmp_path,
    )
    assert pending["compaction_count"] == 1
    assert pending["last_compact_pre_tokens"] == 367_084
    assert pending["last_compact_post_tokens"] == 46_688
    assert pending["last_post_compact_base_tokens"] is None
    assert pending["post_compact_base_warning_tokens"] == 150_000
    assert pending["compact_count_backstop"] == 0
    assert pending["compaction_history"] == [
        {
            "pre_tokens": 367_084,
            "post_tokens": 46_688,
            "post_compact_base_tokens": None,
            "trigger": "auto",
            "timestamp": "2026-12-18T17:00:00Z",
        }
    ]

    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": "claude-compact",
                    "parent_tool_use_id": None,
                    "message": {
                        "usage": {
                            "input_tokens": 1_200,
                            "cache_creation_input_tokens": 98_673,
                            "cache_read_input_tokens": 20_000,
                        }
                    },
                }
            )
            + "\n"
        )
    after_first = sync_compaction_telemetry("claude-compact", state_root=tmp_path)
    assert after_first["compaction_count"] == 1
    assert after_first["last_post_compact_base_tokens"] == 119_873

    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "sessionId": "claude-compact",
                    "timestamp": "2026-12-18T17:20:00Z",
                    "compactMetadata": {"trigger": "auto", "preTokens": 385_000, "postTokens": 51_000},
                }
            )
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": "claude-compact",
                    "parent_tool_use_id": None,
                    "message": {
                        "usage": {
                            "input_tokens": 2_200,
                            "cache_creation_input_tokens": 112_000,
                            "cache_read_input_tokens": 50_000,
                        }
                    },
                }
            )
            + "\n"
        )
    after_second = sync_compaction_telemetry("claude-compact", state_root=tmp_path)
    assert after_second["compaction_count"] == 2
    assert after_second["last_compact_pre_tokens"] == 385_000
    assert after_second["last_compact_post_tokens"] == 51_000
    assert after_second["last_post_compact_base_tokens"] == 164_200
    assert [row["pre_tokens"] for row in after_second["compaction_history"]] == [367_084, 385_000]
    assert [row["post_compact_base_tokens"] for row in after_second["compaction_history"]] == [119_873, 164_200]
    assert read_record("claude-compact", state_root=tmp_path) == after_second


def test_session_record_rejects_unapproved_or_malformed_compaction_history_fields(tmp_path: Path) -> None:
    """Defect class: unapproved secret-bearing or malformed fields sneak into session records via compaction_history."""
    record = update_session(
        "bad-history",
        profile_id="native_claude",
        observed_model="claude-opus-5-5",
        provenance="session-start",
        state_root=tmp_path,
    )
    record["compaction_history"] = [{"pre_tokens": 367_084, "secret_prompt": "must-reject"}]
    with pytest.raises(SessionRecordError, match="unsupported fields: secret_prompt"):
        write_record("bad-history", record, state_root=tmp_path)

    record["compaction_history"] = [{"pre_tokens": True, "post_compact_base_tokens": -1}]
    with pytest.raises(SessionRecordError, match="non-negative integer"):
        write_record("bad-history", record, state_root=tmp_path)

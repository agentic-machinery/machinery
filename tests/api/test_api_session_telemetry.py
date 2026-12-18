"""Per-session telemetry for Monitor API JSON responses."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api.main import app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.telemetry import response as telemetry_response
from lu_machinery.api.telemetry import transcript_tokens
from lu_machinery.lib.session_record import update_session
from tests.helpers import current_sol

CURRENT_SOL = current_sol()


def _write_transcript(path: Path, *, tokens: int = 187_000, prev: int = 125_000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "usage": {
                                "input_tokens": prev - 25_000,
                                "cache_read_input_tokens": 20_000,
                                "cache_creation_input_tokens": 5_000,
                            }
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "usage": {
                                "input_tokens": tokens - 37_000,
                                "cache_read_input_tokens": 30_000,
                                "cache_creation_input_tokens": 7_000,
                            }
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )



def _flat(project_root: Path) -> str:
    """Claude Code's project directory name: every non-alphanumeric character becomes ``-``."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(project_root.resolve()))


def _select_root(monkeypatch, root: Path) -> None:
    """Point the API at ``root`` for both the transcript and the session record.

    Machinery reads the caller's transcript under the configured product root and the session
    record from the shared state root (#92, #123); the product suite patched one checkout root
    for both.
    """
    monkeypatch.setattr(telemetry_response.config, "PROJECT_ROOT", root)
    monkeypatch.setattr(telemetry_response, "state_root", lambda *_args, **_kwargs: root)


@pytest.fixture
def telemetry_enabled(monkeypatch):
    monkeypatch.delenv("AGENT_NO_TELEMETRY_FOOTER", raising=False)
    monkeypatch.setenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", "1")
    monkeypatch.delenv("LEARN_UKRAINIAN_TRANSCRIPT_PATH", raising=False)
    monkeypatch.delenv("CLAUDE_TRANSCRIPT_PATH", raising=False)
    # These cases model the default Claude account directory under HOME.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    # These hermetic roots are not Git repositories. Model the canonical primary
    # checkout as the supplied root; a separate regression below covers linked roots.
    monkeypatch.setattr(
        transcript_tokens, "canonical_state_root", lambda project_root: project_root
    )


def test_session_hit_returns_caller_match_telemetry(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    home = tmp_path / "home"
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    session_id = "abc-session-123"
    flat = _flat(project_root)
    transcript = home / ".claude" / "projects" / flat / f"{session_id}.jsonl"
    _write_transcript(transcript)

    monkeypatch.setenv("HOME", str(home))
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get(f"/api/state/manifest?session={session_id}")

    assert response.status_code == 200
    telemetry = response.json()["_telemetry"]
    assert telemetry["ctx"] == 187_000
    assert telemetry["caller_match"] is True
    assert telemetry["transcript"] == f"{session_id}.jsonl"
    assert telemetry["source"] == "transcript-jsonl"


def test_session_manifest_telemetry_does_not_require_footer_environment(
    tmp_path,
    monkeypatch,
) -> None:
    """The daemon's optional footer setting cannot gate caller context."""
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    session_id = "daemon-session-123"
    transcript = tmp_path / "official transcripts" / "daemon.jsonl"
    _write_transcript(transcript)
    update_session(
        session_id,
        transcript_path=str(transcript),
        provenance="SessionStart",
        state_root=project_root,
    )
    monkeypatch.delenv("AGENT_NO_TELEMETRY_FOOTER", raising=False)
    monkeypatch.delenv("LEARN_UKRAINIAN_TELEMETRY_FOOTER", raising=False)
    _select_root(monkeypatch, project_root)
    monkeypatch.setattr(
        transcript_tokens, "canonical_state_root", lambda project_root: project_root
    )

    response = TestClient(app).get(f"/api/state/manifest?session={session_id}")

    assert response.status_code == 200
    telemetry = response.json()["_telemetry"]
    assert telemetry["ctx"] == 187_000
    assert telemetry["caller_match"] is True
    assert telemetry["transcript"] == "daemon.jsonl"


def test_session_record_drives_capacity_provenance_and_mismatch(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    session_id = "recorded-sol-session"
    transcript = tmp_path / "official transcripts" / "sol.jsonl"
    _write_transcript(transcript)
    update_session(
        session_id,
        transcript_path=str(transcript),
        observed_model=CURRENT_SOL,
        profile_id="sol_lead",
        provenance="SessionStart",
        state_root=project_root,
    )
    update_session(
        session_id,
        observed_context_window=360_000,
        observed_context_window_provenance=(
            "statusline.context_window.context_window_size"
        ),
        provenance="statusline",
        state_root=project_root,
    )
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get(f"/api/state/manifest?session={session_id}")

    assert response.status_code == 200
    telemetry = response.json()["_telemetry"]
    assert telemetry["caller_match"] is True
    assert telemetry["transcript"] == "sol.jsonl"
    assert telemetry["declared_model"] == CURRENT_SOL
    assert telemetry["observed_model"] == CURRENT_SOL
    assert telemetry["declared_context_limit"] == 272_000
    assert telemetry["actual_context_limit"] == 360_000
    assert telemetry["selected_profile"] == "sol_lead"
    assert telemetry["percentage"] == pytest.approx(187_000 * 100 / 360_000)
    assert telemetry["provenance"] == (
        "statusline.context_window.context_window_size"
    )
    assert telemetry["mismatch"] is True
    assert telemetry["profile_trusted"] is True
    assert telemetry["profile_resolution_reason"] == "explicit-profile"


def test_linked_worktree_reads_record_from_canonical_primary_checkout(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    linked_root = tmp_path / "linked-worktree"
    primary_root = tmp_path / "primary-checkout"
    linked_root.mkdir()
    primary_root.mkdir()
    session_id = "linked-worktree-session"
    transcript = tmp_path / "official transcripts" / "linked.jsonl"
    _write_transcript(transcript, tokens=144_000)
    update_session(
        session_id,
        transcript_path=str(transcript),
        observed_model=CURRENT_SOL,
        profile_id="sol_lead",
        provenance="SessionStart",
        state_root=primary_root,
    )
    _select_root(monkeypatch, linked_root)
    monkeypatch.setattr(
        transcript_tokens,
        "canonical_state_root",
        lambda project_root: primary_root if project_root == linked_root else project_root,
    )

    response = TestClient(app).get(f"/api/state/manifest?session={session_id}")

    telemetry = response.json()["_telemetry"]
    assert telemetry["caller_match"] is True
    assert telemetry["ctx"] == 144_000
    assert telemetry["transcript"] == "linked.jsonl"
    assert telemetry["actual_context_limit"] == 272_000
    assert telemetry["selected_profile"] == "sol_lead"


def test_session_miss_returns_not_found_reason(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    home = tmp_path / "home"
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get("/api/state/manifest?session=missing-session")

    telemetry = response.json()["_telemetry"]
    assert telemetry["ctx"] is None
    assert telemetry["caller_match"] is False
    assert telemetry["reason"] == "session-transcript-not-found"


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"params": {"session": "bad..id!"}},
        {"headers": {"X-Session-Id": "x" * 129}},
    ],
)
def test_invalid_session_id_degrades_without_failing_manifest(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
    request_kwargs,
) -> None:
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get("/api/state/manifest", **request_kwargs)

    assert response.status_code == 200
    telemetry = response.json()["_telemetry"]
    assert telemetry["caller_match"] is False
    assert telemetry["reason"] == "invalid-session-id"


def test_corrupt_session_record_degrades_without_failing_manifest(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    session_id = "corrupt-session"
    records = project_root / ".agent" / "sessions"
    records.mkdir(parents=True)
    (records / f"{session_id}.json").write_text("{not-json", encoding="utf-8")
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get(f"/api/state/manifest?session={session_id}")

    assert response.status_code == 200
    telemetry = response.json()["_telemetry"]
    assert telemetry["caller_match"] is False
    assert telemetry["reason"] == "session-record-error"


def test_no_session_param_shape_with_newest_sidecar(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    home = tmp_path / "home"
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    flat = _flat(project_root)
    transcript = home / ".claude" / "projects" / flat / "newest.jsonl"
    _write_transcript(transcript)

    monkeypatch.setenv("HOME", str(home))
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get("/api/state/manifest")

    telemetry = response.json()["_telemetry"]
    assert telemetry["ctx"] is None
    assert telemetry["reason"] == "no-session-param"
    assert telemetry["newest_transcript"]["ctx"] == 187_000
    assert telemetry["newest_transcript"]["transcript"] == "newest.jsonl"


def test_query_session_wins_over_header(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    home = tmp_path / "home"
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    flat = _flat(project_root)
    query_session = "query-session"
    header_session = "header-session"
    _write_transcript(
        home / ".claude" / "projects" / flat / f"{query_session}.jsonl",
        tokens=111_000,
    )
    _write_transcript(
        home / ".claude" / "projects" / flat / f"{header_session}.jsonl",
        tokens=222_000,
    )

    monkeypatch.setenv("HOME", str(home))
    _select_root(monkeypatch, project_root)

    response = TestClient(app).get(
        f"/api/state/manifest?session={query_session}",
        headers={"X-Session-Id": header_session},
    )

    assert response.json()["_telemetry"]["ctx"] == 111_000
    assert response.json()["_telemetry"]["transcript"] == f"{query_session}.jsonl"


def test_session_given_does_not_use_cross_checkout_fallback(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    home = tmp_path / "home"
    project_root = tmp_path / "learn-ukrainian"
    project_root.mkdir()
    other_project = home / ".claude" / "projects" / "other-learn-ukrainian-clone"
    other_project.mkdir(parents=True)
    _write_transcript(other_project / "foreign.jsonl", tokens=999_000)

    monkeypatch.setenv("HOME", str(home))
    _select_root(monkeypatch, project_root)

    paths = transcript_tokens.resolve_transcript_paths(
        project_root,
        session="missing-but-foreign-exists",
    )
    assert paths == []

    response = TestClient(app).get(
        "/api/state/manifest?session=missing-but-foreign-exists",
    )
    assert response.json()["_telemetry"]["reason"] == "session-transcript-not-found"


def test_transcripts_come_only_from_the_configured_claude_account(
    tmp_path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    """Defect class: a transcript read from outside the configured account's own project directory.

    Members: the HOME default ignoring ``CLAUDE_CONFIG_DIR``, a cross-checkout name glob, and a
    project name flattened differently from Claude Code (only ``/`` replaced, not ``.`` or ``_``).
    """
    home = tmp_path / "home"
    account = tmp_path / "account.b"
    project_root = tmp_path / "work_tree" / ".checkouts" / "learn-ukrainian"
    project_root.mkdir(parents=True)
    flat = _flat(project_root)
    assert "." not in flat and "_" not in flat
    own = account / "projects" / flat / "own.jsonl"
    _write_transcript(own, tokens=111_000)
    _write_transcript(home / ".claude" / "projects" / flat / "default-account.jsonl", tokens=222_000)
    _write_transcript(account / "projects" / "-srv-learn-ukrainian-other" / "foreign.jsonl", tokens=333_000)
    _write_transcript(account / "projects" / str(project_root.resolve()).replace("/", "-") / "slash-only.jsonl")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(account))

    assert transcript_tokens.resolve_transcript_paths(project_root) == [own]
    assert transcript_tokens.resolve_transcript_paths(project_root, session="own") == [own]
    assert transcript_tokens.resolve_transcript_paths(project_root, session="default-account") == []


def test_session_current_api_exposes_post_compaction_fields_and_explicit_nulls(
    tmp_path: Path,
    monkeypatch,
    telemetry_enabled,
) -> None:
    """Defect class: Monitor /api/session/current omits compaction history, fabricates a base, or leaks paths."""
    project_root = tmp_path / "learn-ukrainian"
    state_dir = project_root / "docs" / "session-state"
    state_dir.mkdir(parents=True)
    (state_dir / "current.md").write_text("# Session\nActive.\n", encoding="utf-8")
    monkeypatch.setattr(app.state, "ctx", fixture_context(project_root))
    _select_root(monkeypatch, project_root)

    session_id = "claude-compact-api"
    transcript = tmp_path / "official" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {
                "type": "system",
                "subtype": "compact_boundary",
                "sessionId": session_id,
                "timestamp": "2026-12-18T17:00:00Z",
                "compactMetadata": {"trigger": "auto", "preTokens": 367_084, "postTokens": 46_688},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    update_session(
        session_id,
        transcript_path=str(transcript),
        observed_model="claude-opus-5-5",
        profile_id="native_claude",
        provenance="SessionStart",
        state_root=project_root,
    )

    client = TestClient(app)
    pending_resp = client.get(f"/api/session/current?format=json&session={session_id}")
    assert pending_resp.status_code == 200
    pending_body = pending_resp.json()
    assert pending_body["compaction"] == {
        "session_id": session_id,
        "status": "awaiting-post-compact-request",
        "compaction_count": 1,
        "last_compact_pre_tokens": 367_084,
        "last_compact_post_tokens": 46_688,
        "last_post_compact_base_tokens": None,
        "compaction_history": [
            {
                "pre_tokens": 367_084,
                "post_tokens": 46_688,
                "post_compact_base_tokens": None,
                "trigger": "auto",
                "timestamp": "2026-12-18T17:00:00Z",
            }
        ],
        "post_compact_base_warning_tokens": 150_000,
        "compact_count_backstop": 0,
    }
    assert str(transcript) not in pending_resp.text

    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": session_id,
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
        handle.write(
            json.dumps(
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "sessionId": session_id,
                    "timestamp": "2026-12-18T17:15:00Z",
                    "compactMetadata": {"trigger": "auto", "preTokens": 390_000, "postTokens": 52_000},
                }
            )
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": session_id,
                    "parent_tool_use_id": None,
                    "message": {
                        "usage": {
                            "input_tokens": 2_500,
                            "cache_creation_input_tokens": 120_000,
                            "cache_read_input_tokens": 40_000,
                        }
                    },
                }
            )
            + "\n"
        )

    full_resp = client.get(f"/api/session/current?format=json&session={session_id}")
    assert full_resp.status_code == 200
    full_body = full_resp.json()
    assert full_body["compaction"]["status"] == "ok"
    assert full_body["compaction"]["compaction_count"] == 2
    assert full_body["compaction"]["last_compact_pre_tokens"] == 390_000
    assert full_body["compaction"]["last_compact_post_tokens"] == 52_000
    assert full_body["compaction"]["last_post_compact_base_tokens"] == 162_500
    assert [row["post_compact_base_tokens"] for row in full_body["compaction"]["compaction_history"]] == [
        119_873,
        162_500,
    ]
    assert full_body["_telemetry"]["compaction_count"] == 2
    assert full_body["_telemetry"]["last_post_compact_base_tokens"] == 162_500

    # Missing, invalid, unavailable, and corrupt sessions all degrade cleanly to explicit nulls.
    no_param = client.get("/api/session/current?format=json").json()["compaction"]
    assert no_param["status"] == "no-session-param"
    assert no_param["compaction_count"] is None
    assert no_param["last_post_compact_base_tokens"] is None

    invalid = client.get("/api/session/current?format=json&session=bad..id!").json()["compaction"]
    assert invalid["status"] == "invalid-session-id"
    assert invalid["last_post_compact_base_tokens"] is None

    missing = client.get("/api/session/current?format=json&session=unknown-session").json()["compaction"]
    assert missing["status"] == "unavailable"
    assert missing["last_post_compact_base_tokens"] is None

    corrupt_path = project_root / ".agent" / "sessions" / "corrupt-compact.json"
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_text("{broken", encoding="utf-8")
    corrupt = client.get("/api/session/current?format=json&session=corrupt-compact").json()["compaction"]
    assert corrupt["status"] == "session-record-error"
    assert corrupt["last_post_compact_base_tokens"] is None

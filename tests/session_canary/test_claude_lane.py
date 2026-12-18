"""Claude compact event lifecycle, with real session records and launcher capsules."""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace

import pytest

from lu_machinery.hooks import session_start_gate
from lu_machinery.session_canary import claude_lane as lane
from lu_machinery.session_canary import shared_hydration
from tests.session_canary.test_shared_hydration import _published, _remote_stream

FACTS = [
    "go | restore export | readers need offline access",
    "stop | changing defaults | preserve existing clients",
    "wait | storage choice | determines retention",
    "go | incremental export | bounded memory",
    "stop | bulk writes | prevent partial files",
    "hold | public release | require independent review",
    "active | stream records | avoid loading full dataset",
    "wait | parser update | accept streamed input",
    "go | verify round trip | detect lost fields",
    "go | compare exports | find missing records",
]


@pytest.fixture
def launch(tmp_path, monkeypatch, request):
    epic, cto = getattr(request, "param", ("epics", True))
    sid = str(uuid.uuid4())
    transcript = tmp_path / f"{sid}.jsonl"
    transcript.touch()
    capsule = tmp_path / ".agent/session-capsules/epic-123/test.json"
    capsule.parent.mkdir(parents=True)
    capsule.write_text(json.dumps({
        "launcher": "start-claude-cto.sh" if cto else "start-claude-driver.sh",
        "session_id": "session-fixture", "lease_id": "lease-fixture", "process_id": 1234,
    }))
    monitor = _remote_stream(monkeypatch)
    monitor["lease"]["holder"].update(agent="claude", harness="claude-code")
    for key in lane._EXCLUDED:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("LU_HOST_CONTEXT", raising=False)
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    for name, value in {
        "SESSION_STREAM_AGENT": "claude", "SESSION_STREAM_HARNESS": "claude-code",
        "SESSION_EPIC": epic, "SESSION_SEAT": "cto" if cto else "", "SESSION_HANDOFF_AGENT": f"claude-{epic}",
        "CLAUDE_PROJECT_DIR": tmp_path, "LC_SESSION_ROOT": tmp_path, "LU_STATE_ROOT": tmp_path,
        "LU_DRIVER_STATE_FILE": tmp_path / ".claude" / f"{epic}-epic/DRIVER-STATE.md",
        "SESSION_SUPERVISOR_CAPSULE_PATH": capsule, "LEARN_UKRAINIAN_SESSION_ID": sid,
        "LEARN_UKRAINIAN_REQUESTED_MODEL_ID": "claude-opus-5-5[1m]",
    }.items():
        monkeypatch.setenv(name, str(value))
    note = {"id": "C-1243", "statement": "Private handoff details"}
    monkeypatch.setattr(lane, "stream_lane", lambda stream: epic if stream == "epic:123" else None)
    monkeypatch.setattr(lane.handoff_select, "read_newest_handoff_note", lambda _: note)
    monkeypatch.setattr(shared_hydration, "_fetch_remote_stream", lambda *a, **kw: _published(monitor))
    journal = tmp_path / "journal"
    cli = tmp_path / "tracker"
    cli.write_text(
        '#!/bin/sh\n[ "$1 $2" = "journal add" ] || exit 1\n'
        'printf "%s %s\\n" "$LU_INBOX_WORKER" "$*" >> "$JOURNAL"\necho 123\n'
    )
    cli.chmod(0o700)
    monkeypatch.setenv("JOURNAL", str(journal))
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(cli))
    args = SimpleNamespace(
        record_session_id=sid, session_id=sid, source="startup", observed_model="claude-opus-5-5",
        profile_id="native_claude", primary_checkout=str(tmp_path), repo_root=str(tmp_path), project_dir=str(tmp_path),
        transcript_path=str(transcript), agent_type=None,
    )
    assert session_start_gate.phase_session_record(args) == {"status": "ok"}
    assert json.loads(capsule.read_text())["native_session_id"] == sid
    payload = {"session_id": sid, "transcript_path": str(transcript), "cwd": str(tmp_path),
               "model": args.observed_model, "hook_event_name": "SessionStart", "source": "compact",
               "prompt_id": str(uuid.uuid4())}
    return SimpleNamespace(
        payload=payload, transcript=transcript, capsule=capsule, monitor=monitor, journal=journal,
        note=note, sid=sid, state=tmp_path / ".agent/sessions" / f"{sid}.recall",
    )


def _boundary(launch, tokens, *, foreign=False):
    row = {"type": "system", "subtype": "compact_boundary", "uuid": str(uuid.uuid4()),
           "sessionId": "foreign" if foreign else launch.sid, "compactMetadata": {"preTokens": tokens}}
    with launch.transcript.open("a") as out:
        out.write(json.dumps(row) + "\n")


def _issue(launch):
    message = lane.issue(lane._seat(launch.payload), launch.payload)
    assert "Private handoff details" not in message and "restore export" not in message
    assert all(question in message for question in lane.recall_core.JUDGMENT_QUESTIONS)
    return message.split("--event ")[1].splitlines()[0]


@pytest.mark.parametrize("launch", [("epics", True), ("devops", False), ("epics", False)], indirect=True)
def test_four_distinct_passes_keep_exact_seat_and_failure_signals_existing_handoff(launch):
    lease = launch.capsule.read_bytes()
    lane.mint(lane._seat(None), FACTS)
    events = set()
    for iteration in range(5):
        launch.payload["prompt_id"] = str(uuid.uuid4())
        event = _issue(launch)
        assert lane.awaiting_score(launch.sid)
        events.add(event)
        _boundary(launch, 12345 + iteration if iteration else None)
        answers = [*FACTS[:8], "", ""]
        if iteration == 4:
            answers[5] = "go | public release | require independent review"
        rc, message = lane.score(lane._seat(None), event, answers)
        if iteration == 4:
            assert rc == 2 and "FAIL-HANDOFF" in message
            assert ("lu-start-cto --restart" if os.environ["SESSION_SEAT"] else "thread-rollover") in message
            with pytest.raises(lane.RecallError, match="probe_frozen"):
                lane.mint(lane._seat(None), FACTS)
        else:
            assert rc == 0 and "PASS 8/10" in message and not lane.awaiting_score(launch.sid)
    assert len(events) == 5
    assert launch.capsule.read_bytes() == lease
    assert launch.state.stat().st_mode & 0o777 == 0o600
    journal = launch.journal.read_text()
    assert "restore export" not in journal + launch.state.read_text()
    assert "Private handoff" not in journal and str(launch.transcript) not in journal
    results = [json.loads(row.split("--body ")[1]) for row in journal.splitlines() if ":result " in row]
    assert [row["context_tokens"] for row in results] == ["unknown", 12346, 12347, 12348, 12349]
    assert [row["count"] for row in results] == [1, 2, 3, 4, 5]
    assert {row["event"] for row in results} == events


def test_duplicate_hook_or_replayed_score_never_adds_a_compact_or_allows_a_second_try(launch):
    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    assert _issue(launch) == event
    with pytest.raises(lane.RecallError, match="foreign_event"):
        lane.score(lane._seat(None), "stale", FACTS)
    assert lane.score(lane._seat(None), event, [""] * 10)[0] == 2
    with pytest.raises(lane.RecallError, match="duplicate_score"):
        lane.score(lane._seat(None), event, FACTS)
    with pytest.raises(lane.RecallError, match="duplicate_event"):
        _issue(launch)
    keys = [row.split("--source-key ")[1].split()[0] for row in launch.journal.read_text().splitlines()]
    assert set(keys) == {f"claude-compact:{event}:opened", f"claude-compact:{event}:result"}


@pytest.mark.parametrize("change", ["model", "transcript_path", "session_id", "source", "generation", "dispatch", "agent_id"])
def test_foreign_or_worker_hook_cannot_create_a_recall_record(launch, monkeypatch, change):
    if change == "generation":
        launch.monitor["lease"]["generation"] += 1
    elif change == "dispatch":
        monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "ordinary-review")
    else:
        launch.payload[change] = "foreign"
    with pytest.raises(ValueError):
        _issue(launch)
    assert not launch.journal.exists() and not launch.state.exists()


def test_stale_note_or_missing_probe_cannot_count_as_pass_or_failed_recall(launch):
    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    launch.note["statement"] = "Hold lifted"
    with pytest.raises(lane.RecallError, match="missing_or_stale_probe"):
        lane.score(lane._seat(None), event, FACTS)
    assert '"score": "unknown"' in launch.journal.read_text().splitlines()[-1]
    assert lane.awaiting_score(launch.sid)


def test_damaged_receipt_and_foreign_marker_do_not_unlock_hydration(launch):
    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    _boundary(launch, 12345, foreign=True)
    with pytest.raises(lane.RecallError, match="foreign_boundary"):
        lane.score(lane._seat(None), event, FACTS)
    launch.state.write_text(launch.state.read_text().replace("pending", "PASS"))
    with pytest.raises(lane.RecallError, match="corrupt_recall"):
        lane.awaiting_score(launch.sid)


def test_backstop_is_explicit_and_never_reported_as_failed_judgment(launch, monkeypatch):
    monkeypatch.setattr(lane, "get_profile", lambda _: {"compact_count_backstop": 1})
    lane.mint(lane._seat(None), FACTS)
    rc, message = lane.score(lane._seat(None), _issue(launch), FACTS)
    assert rc == 2 and "backstop 10/10" in message and "FAIL-HANDOFF" not in message


def test_resume_before_scoring_reissues_same_questions_without_a_snapshot(launch, monkeypatch, capsys):
    import io
    import sys

    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    monkeypatch.setattr(sys, "argv", ["claude_lane", "resume"])
    payload = json.dumps({**launch.payload, "source": "resume"}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert lane.main() == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"] == lane._questions(event)
    assert lane.score(lane._seat(None), event, FACTS)[0] == 0
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert lane.main() == 0
    assert not capsys.readouterr().out


@pytest.mark.parametrize("age,expected", [(5, 245000), (600, "unknown")])
def test_missing_probe_journals_unknown_score_and_only_fresh_observations(launch, age, expected):
    seat = lane._seat(launch.payload)
    seat.record.update(observed_context_used_tokens=245000, observed_context_used_at_epoch=int(lane.time.time()) - age)
    lane.issue(seat, launch.payload)
    row = json.loads(launch.journal.read_text().split("--body ")[1])
    assert row["context_tokens"] == expected
    with pytest.raises(lane.RecallError, match="missing_or_stale_probe"):
        lane.score(lane._seat(None), row["event"], FACTS)
    assert lane.awaiting_score(launch.sid)
    assert '"score": "unknown"' in launch.journal.read_text().splitlines()[-1]


def test_journal_failure_after_score_never_permits_retries_or_recovery(launch, monkeypatch):
    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", "")
    with pytest.raises(lane.RecallError, match="journal_unavailable"):
        lane.score(lane._seat(None), event, FACTS)
    assert lane.awaiting_score(launch.sid)
    with pytest.raises(lane.RecallError, match="duplicate_score"):
        lane.score(lane._seat(None), event, FACTS)


def test_model_change_between_compact_and_scoring_cannot_pass(launch, monkeypatch):
    lane.mint(lane._seat(None), FACTS)
    _issue(launch)
    monkeypatch.setenv("LEARN_UKRAINIAN_REQUESTED_MODEL_ID", "claude-sonnet-5-5")
    with pytest.raises(lane.RecallError, match="unverified_model"):
        lane._seat(None)
    assert lane.awaiting_score(launch.sid)


def test_null_compact_metadata_leaves_an_unknown_measurement_without_losing_valid_recall(launch):
    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    marker = {"type": "system", "subtype": "compact_boundary", "uuid": str(uuid.uuid4()),
              "sessionId": launch.sid, "compactMetadata": None}
    launch.transcript.write_text('["compact_boundary"]\n' + json.dumps(marker) + "\n")
    assert lane.score(lane._seat(None), event, FACTS)[0] == 0
    assert '"context_tokens": "unknown"' in launch.journal.read_text().splitlines()[-1]


@pytest.mark.parametrize("raw", ["null", "[]", "{}", "{"])
def test_invalid_private_wrapper_always_reports_corrupt_recall(launch, raw):
    lane.mint(lane._seat(None), FACTS)
    launch.state.write_text(raw)
    with pytest.raises(lane.RecallError, match="corrupt_recall"):
        lane.awaiting_score(launch.sid)


def test_native_compact_requires_model_even_when_startup_omits_it(launch):
    # The native startup and resume events can omit a model. Compact supplies it.
    record = launch.state.with_suffix(".json")
    data = json.loads(record.read_text())
    del data["observed_model_id"]
    record.write_text(json.dumps(data))
    lane.mint(lane._seat(None), FACTS)
    del launch.payload["model"]
    with pytest.raises(lane.RecallError, match="unverified_model"):
        _issue(launch)
    for model in ("", None, {}, {"id": 5}, {"id": "claude-sonnet-5-5"}):
        launch.payload["model"] = model
        with pytest.raises(lane.RecallError, match="unverified_model"):
            _issue(launch)
    launch.payload["model"] = {"id": "claude-opus-5-5"}
    assert lane.score(lane._seat(None), _issue(launch), FACTS)[0] == 0


def test_compact_recall_writes_dedicated_type_and_falls_back_cleanly_for_legacy_cli(launch, tmp_path, monkeypatch):
    """Defect class: compact recall writes uncategorized human notes or crashes on older CLI wrappers lacking compact_recall."""
    lane.mint(lane._seat(None), FACTS)
    event = _issue(launch)
    lines = launch.journal.read_text().splitlines()
    assert len(lines) == 1
    assert "--type compact_recall" in lines[0]
    assert f"--source-key claude-compact:{event}:opened" in lines[0]
    body = json.loads(lines[0].split("--body ")[1])
    assert body["telemetry_kind"] == "compact_recall"
    assert body["event"] == event

    # Simulate an older wrapper/DB rejecting compact_recall: must fall back to --type note while keeping telemetry_kind and source_key.
    legacy_log = tmp_path / "legacy-journal"
    legacy_cli = tmp_path / "legacy-tracker"
    legacy_cli.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "compact_recall" ]; then\n'
        '    echo "error: argument --type: invalid choice: \'compact_recall\'" >&2\n'
        "    exit 2\n"
        "  fi\n"
        "done\n"
        'printf "%s %s\\n" "$LU_INBOX_WORKER" "$*" >> "$LEGACY_JOURNAL"\n'
        "echo 456\n",
        encoding="utf-8",
    )
    legacy_cli.chmod(0o700)
    monkeypatch.setenv("LEGACY_JOURNAL", str(legacy_log))
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(legacy_cli))
    rc, _ = lane.score(lane._seat(None), event, FACTS)
    assert rc == 0
    legacy_lines = legacy_log.read_text().splitlines()
    assert len(legacy_lines) == 1
    assert "--type note" in legacy_lines[0]
    assert f"--source-key claude-compact:{event}:result" in legacy_lines[0]
    assert json.loads(legacy_lines[0].split("--body ")[1])["telemetry_kind"] == "compact_recall"

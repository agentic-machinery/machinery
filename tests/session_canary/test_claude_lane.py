"""Native Claude identity recovery with real session records and launcher capsules."""

from __future__ import annotations

import io
import json
import sys
import uuid
from types import SimpleNamespace

import pytest

from lu_machinery.hooks import session_start_gate
from lu_machinery.ops import driver_lanes
from lu_machinery.session_canary import claude_lane as lane
from lu_machinery.session_canary import shared_hydration
from tests.session_canary.test_shared_hydration import _published, _remote_stream

# Models no code names: the check can only know them from the configuration.
CONFIGURED = {"cto": "claude-fixture-9", "driver": "claude-fixture-8", "interactive": "claude-fixture-7"}


@pytest.fixture
def launch(tmp_path, monkeypatch, request):
    epic, cto = getattr(request, "param", ("devops", False))
    model = CONFIGURED["cto" if cto else "driver"]
    data = json.loads(driver_lanes.DATA_FILE.read_text())
    lanes = tmp_path / "driver_lanes.json"
    lanes.write_text(json.dumps({**data, "claude_models": CONFIGURED}))
    monkeypatch.setattr(driver_lanes, "DATA_FILE", lanes)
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
        "LEARN_UKRAINIAN_REQUESTED_MODEL_ID": f"{model}[1m]",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(lane, "stream_lane", lambda stream: epic if stream == "epic:123" else None)
    monkeypatch.setattr(shared_hydration, "_fetch_remote_stream", lambda *a, **kw: _published(monitor))
    args = SimpleNamespace(
        record_session_id=sid, session_id=sid, source="startup", observed_model=model,
        profile_id="native_claude", primary_checkout=str(tmp_path), repo_root=str(tmp_path), project_dir=str(tmp_path),
        transcript_path=str(transcript), agent_type=None,
    )
    assert session_start_gate.phase_session_record(args) == {"status": "ok"}
    assert json.loads(capsule.read_text())["native_session_id"] == sid
    payload = {"session_id": sid, "transcript_path": str(transcript), "cwd": str(tmp_path),
               "model": args.observed_model, "hook_event_name": "SessionStart", "source": "compact",
               "prompt_id": str(uuid.uuid4())}
    return SimpleNamespace(payload=payload, capsule=capsule, monitor=monitor, sid=sid, model=model)


@pytest.mark.parametrize("launch", [("epics", True), ("devops", False), ("epics", False)], indirect=True)
def test_compact_restores_identity_without_rearming_retired_gate(launch, tmp_path, monkeypatch, capsys):
    """Stale recall data must not block recovery or trigger a new question set."""
    env = tmp_path / "session.env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env))
    capsule = launch.capsule.read_bytes()
    marker = tmp_path / ".agent/sessions" / f"{launch.sid}.recall"
    marker.write_text("stale")
    monkeypatch.setattr(sys, "argv", ["claude_lane", "compact"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(launch.payload).encode())))
    assert lane.main() == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "lu-driver-state render" in context and "handoff_note" in context
    assert "lease" in context and "live workers" in context
    assert not any(word in context.lower() for word in ("recall", "mint", "score", "stop", "unverified"))
    assert f"LEARN_UKRAINIAN_SESSION_ID={launch.sid}" in env.read_text()
    assert launch.capsule.read_bytes() == capsule
    assert marker.read_text() == "stale"


@pytest.mark.parametrize("change", ["model", "transcript_path", "session_id", "source", "generation", "dispatch", "agent_id"])
def test_foreign_or_worker_hook_cannot_export_launch_identity(launch, tmp_path, monkeypatch, change):
    env = tmp_path / "session.env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env))
    if change == "generation":
        launch.monitor["lease"]["generation"] += 1
    elif change == "dispatch":
        monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "ordinary-review")
    else:
        launch.payload[change] = "foreign"
    with pytest.raises(ValueError):
        lane._restore_identity(launch.payload)
    assert not env.exists()


def test_native_compact_requires_model_even_when_startup_omits_it(launch, tmp_path):
    record = tmp_path / ".agent/sessions" / f"{launch.sid}.json"
    data = json.loads(record.read_text())
    del data["observed_model_id"]
    record.write_text(json.dumps(data))
    del launch.payload["model"]
    with pytest.raises(ValueError, match="unverified_model"):
        lane._restore_identity(launch.payload)
    for model in ("", None, {}, {"id": 5}, {"id": "claude-sonnet-5-5"}):
        launch.payload["model"] = model
        with pytest.raises(ValueError, match="unverified_model"):
            lane._restore_identity(launch.payload)
    launch.payload["model"] = {"id": launch.model}
    lane._restore_identity(launch.payload)


@pytest.mark.parametrize("launch", [("epics", True), ("devops", False)], indirect=True)
def test_compact_refuses_a_session_on_another_model_than_the_configured_one(launch):
    """Defect class: hardcoded model pin. A consistent session on an unconfigured model is not the seat."""
    data = json.loads(driver_lanes.DATA_FILE.read_text())
    driver_lanes.DATA_FILE.write_text(json.dumps({**data, "claude_models": dict.fromkeys(CONFIGURED, "claude-fixture-10")}))
    with pytest.raises(ValueError, match="unverified_model"):
        lane._restore_identity(launch.payload)

"""Native Claude identity recovery with real session records and launcher capsules."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import uuid
from types import SimpleNamespace

import pytest

from lu_machinery.common.repo_root import machinery_path, machinery_root
from lu_machinery.hooks import session_start_gate
from lu_machinery.review.model_catalog import configured_seat
from lu_machinery.session_canary import claude_lane as lane
from lu_machinery.session_canary import shared_hydration
from tests.helpers.lane_overrides import INVENTED_MODEL, UNCERTIFIED_MODEL, override_directory
from tests.session_canary.test_shared_hydration import _published, _remote_stream


@pytest.fixture
def launch(tmp_path, monkeypatch, request):
    epic, cto = getattr(request, "param", ("devops", False))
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
        "LEARN_UKRAINIAN_REQUESTED_MODEL_ID": "claude-opus-5-6[1m]",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(lane, "stream_lane", lambda stream: epic if stream == "epic:123" else None)
    monkeypatch.setattr(shared_hydration, "_fetch_remote_stream", lambda *a, **kw: _published(monitor))
    args = SimpleNamespace(
        record_session_id=sid, session_id=sid, source="startup", observed_model="claude-opus-5-6",
        profile_id="native_claude", primary_checkout=str(tmp_path), repo_root=str(tmp_path), project_dir=str(tmp_path),
        transcript_path=str(transcript), agent_type=None,
    )
    assert session_start_gate.phase_session_record(args) == {"status": "ok"}
    assert json.loads(capsule.read_text())["native_session_id"] == sid
    payload = {"session_id": sid, "transcript_path": str(transcript), "cwd": str(tmp_path),
               "model": args.observed_model, "hook_event_name": "SessionStart", "source": "compact",
               "prompt_id": str(uuid.uuid4())}
    return SimpleNamespace(payload=payload, capsule=capsule, monitor=monitor, sid=sid)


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
    launch.payload["model"] = {"id": "claude-opus-5-6"}
    lane._restore_identity(launch.payload)


@pytest.mark.parametrize("model", ("claude-opus-5", "claude-haiku-5-5", "claude-unknown-9", "gpt-6.2-sol"))
def test_compact_refuses_a_model_the_catalog_gives_no_seat(launch, tmp_path, monkeypatch, model):
    """A retired, helper, unknown or other-family model keeps the seat when launch, record and event only agree."""
    record = tmp_path / ".agent/sessions" / f"{launch.sid}.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "observed_model_id": model}))
    monkeypatch.setenv("LEARN_UKRAINIAN_REQUESTED_MODEL_ID", model)
    launch.payload["model"] = model
    with pytest.raises(ValueError, match="unverified_model"):
        lane._restore_identity(launch.payload)


@pytest.mark.parametrize("model, admitted", ((INVENTED_MODEL, True), (UNCERTIFIED_MODEL, False)))
def test_compact_and_launcher_judge_an_overridden_seat_model_alike(launch, tmp_path, monkeypatch, model, admitted):
    """Defect class (#3170 D1): the launcher starts a configured model that the compaction check then refuses, or
    either one admits a model the catalog does not certify."""
    monkeypatch.setenv("LU_CONFIG_DIR", str(override_directory(tmp_path, {"cto": {"model": INVENTED_MODEL}})))
    record = tmp_path / ".agent/sessions" / f"{launch.sid}.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "observed_model_id": model}))
    monkeypatch.setenv("LEARN_UKRAINIAN_REQUESTED_MODEL_ID", model)
    launch.payload["model"] = model
    launcher = subprocess.run(
        [sys.executable, "-m", "lu_machinery.review.model_catalog", "--check-retired-model", model, "--driver", "claude"],
        cwd=machinery_root().parent, capture_output=True, text=True, check=False, timeout=30,
    )
    if admitted:
        assert configured_seat("claude", "epics")[0] == model
        assert launcher.returncode == 0, launcher.stderr
        lane._restore_identity(launch.payload)
        return
    refusal = f"model '{model}' is not certified for the claude driver."
    assert launcher.returncode == 4 and launcher.stderr == refusal + "\n"
    with pytest.raises(ValueError, match=re.escape(refusal)):
        lane._restore_identity(launch.payload)


@pytest.mark.parametrize("name", ("session_canary/claude_lane.py", "start-claude-cto.sh"))
def test_seat_files_name_no_model(name):
    """A model id written into either file overrides the configured seat model at the next model change."""
    text = machinery_path(name).read_text(encoding="utf-8")
    assert not re.findall(r"\b(?:claude-)?(?:opus|sonnet|haiku|fable)-?\d[\w.-]*|\bgpt-\d[\w.-]*", text)

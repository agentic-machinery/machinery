"""Restore native Claude launch identity after compaction without claiming a new lease."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.common.epic_selector import validate_epic
from lu_machinery.dispatcher.environment import stream_lane
from lu_machinery.lib import session_record
from lu_machinery.review.model_catalog import load_model_catalog
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_supervisor import bind_cto_capsule

_EXCLUDED = (
    "LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LEARN_UKRAINIAN_DISPATCH_AGENT", "LU_WRITE_BOUNDARY_BROKER",
    "CLAUDE_NON_INTERACTIVE", "LEARN_UKRAINIAN_PIPELINE", "LEARN_UK_PIPELINE", "GEMINI_SESSION", "CODEX_THREAD_ID",
)
_MAX_BYTES = 65536


def candidate() -> bool:
    return bool(
        (os.getenv("SESSION_EPIC") or os.getenv("SESSION_SEAT") == "cto")
        and os.getenv("SESSION_STREAM_HARNESS") == "claude-code"
        and not any(os.getenv(key) for key in _EXCLUDED)
    )


def seat_model(model: str) -> bool:
    """Whether the catalog lets ``model`` hold a Claude driver seat: active, with the orchestration role."""
    spec = load_model_catalog()["models"].get(model.removesuffix("[1m]"), {})
    return (
        spec.get("family") == "anthropic" and spec["lifecycle"] == "active" and "orchestration" in spec["roles"]
    )


def _restore_identity(payload: dict) -> None:
    if not candidate():
        raise ValueError("not_launcher_seat")
    epic = os.environ["SESSION_EPIC"]
    validate_epic(epic)
    cto = os.getenv("SESSION_SEAT") == "cto"
    root = os.environ["LC_SESSION_ROOT"]
    sid = payload.get("session_id")
    if (
        not isinstance(sid, str) or str(uuid.UUID(sid)) != sid
        or not Path(root).is_absolute() or str(Path(root).resolve(strict=True)) != root
        or os.getenv("LU_DRIVER_STATE_FILE") != str(Path(root) / ".claude" / f"{epic}-epic/DRIVER-STATE.md")
        or (cto and epic != "epics") or epic == "cto"
    ):
        raise ValueError("foreign_session")
    record = session_record.read_record(sid)
    if not record or record.get("profile_trusted") is not True or record.get("effective_profile_id") != "native_claude":
        raise ValueError("unverified_profile")
    transcript = Path(record["transcript_path"])
    if transcript.name != f"{sid}.jsonl":
        raise ValueError("foreign_transcript")
    if (
        payload.get("hook_event_name") != "SessionStart" or payload.get("source") != "compact"
        or os.getenv("CLAUDE_PROJECT_DIR") != root or payload.get("transcript_path") != str(transcript)
        or payload.get("agent_id") or not isinstance(payload.get("cwd"), str)
        or not Path(payload["cwd"]).is_absolute() or not Path(payload["cwd"]).resolve().is_relative_to(root)
    ):
        raise ValueError("foreign_event")
    # Startup can omit the model. Compact must independently attest it.
    requested = os.environ.get("LEARN_UKRAINIAN_REQUESTED_MODEL_ID", "").removesuffix("[1m]")
    if not seat_model(requested):
        raise ValueError("unverified_model")
    observed = record.get("observed_model_id", requested)
    if not isinstance(observed, str) or observed.removesuffix("[1m]") != requested:
        raise ValueError("unverified_model")
    model = payload.get("model")
    if isinstance(model, dict):
        model = model.get("id")
    if not isinstance(model, str) or model.removesuffix("[1m]") != requested:
        raise ValueError("unverified_model")
    lease = lease_from_environment()
    if (lease.holder.agent != "claude" or lease.holder.harness != "claude-code"
            or stream_lane(lease.stream_id) != epic):
        raise ValueError("foreign_stream")
    launcher = "start-claude-cto.sh" if cto else "start-claude-driver.sh"
    bind_cto_capsule(lease, sid, launcher, bind=False)
    from lu_machinery.session_canary import shared_hydration

    try:
        # Validate the current Monitor lease, discarding the stream contents.
        shared_hydration._collect_stream_evidence(lease.stream_id, deadline=time.monotonic() + 2)
    except LookupError as exc:
        raise ValueError("inactive_generation") from exc
    session_record.append_to_env_file(record)


def main() -> int:
    """Supply static recovery instructions even when the launch identity cannot be restored."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="""Example: python -m lu_machinery.session_canary.claude_lane compact < SessionStart.json
Outputs: SessionStart JSON with recovery instructions. Only a verified identity is exported.
Exit codes: 0 instructions emitted, 2 invalid arguments.
Related: session-setup.sh and the thread-rollover health reference.""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=["compact"], help="Read the native SessionStart event from stdin.")
    parser.parse_args()
    if os.getenv("SESSION_SEAT") == "cto":
        message = (
            "Reread the CTO skill's references/claude.md. Run lu-driver-state render --lane cto and "
            "lu-driver-state check --lane cto. Read the newest handoff_note and verify the lease and "
            "live workers before acting. Hand over only if the post-compaction starting context exceeds "
            "about 200K tokens or you notice quality problems."
        )
    else:
        message = (
            "Run lu-driver-state render and lu-driver-state check for your lane. Read the newest "
            "handoff_note and verify the lease, live workers and current instructions before acting."
        )
    try:
        raw = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("oversized_input")
        payload = json_depth.loads(raw, max_depth=16)
        if not isinstance(payload, dict):
            raise ValueError("invalid_event")
        _restore_identity(payload)
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError):
        message = "Launch identity could not be verified. " + message
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

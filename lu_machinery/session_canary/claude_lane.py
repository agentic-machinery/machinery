"""Private judgment recall for a launcher-owned Claude seat. Never mutate the lease."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.common.epic_selector import validate_epic
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.safe_unit_install import open_unit_dir, read_unit, write_unit
from lu_machinery.dispatcher.environment import stream_lane
from lu_machinery.lib import session_record
from lu_machinery.lib.context_profiles import get_profile
from lu_machinery.orchestration.process_identity import run_command
from lu_machinery.session_canary import handoff_select, recall_core
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_supervisor import bind_cto_capsule, lease_digest

_EXCLUDED = (
    "LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LEARN_UKRAINIAN_DISPATCH_AGENT", "LU_WRITE_BOUNDARY_BROKER",
    "CLAUDE_NON_INTERACTIVE", "LEARN_UKRAINIAN_PIPELINE", "LEARN_UK_PIPELINE", "GEMINI_SESSION", "CODEX_THREAD_ID",
)
_UNKNOWN = "unknown"
_MAX_BYTES = 65536


class RecallError(ValueError):
    """Only fixed reason codes cross the hook boundary."""


def candidate() -> bool:
    return bool(
        (os.getenv("SESSION_EPIC") or os.getenv("SESSION_SEAT") == "cto")
        and os.getenv("SESSION_STREAM_HARNESS") == "claude-code"
        and not any(os.getenv(key) for key in _EXCLUDED)
    )


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Seat:
    session: str
    lane: str
    generation: int
    binding: str
    transcript: Path
    record: dict


def _seat(payload: dict | None) -> Seat:
    if not candidate():
        raise RecallError("not_launcher_seat")
    epic = os.environ["SESSION_EPIC"]
    validate_epic(epic)
    cto = os.getenv("SESSION_SEAT") == "cto"
    root = os.environ["LC_SESSION_ROOT"]
    sid = payload.get("session_id") if payload is not None else os.getenv("LEARN_UKRAINIAN_SESSION_ID")
    if (
        not isinstance(sid, str) or str(uuid.UUID(sid)) != sid
        or not Path(root).is_absolute() or str(Path(root).resolve(strict=True)) != root
        or os.getenv("LU_DRIVER_STATE_FILE") != str(Path(root) / ".claude" / f"{epic}-epic/DRIVER-STATE.md")
        or (cto and epic != "epics") or epic == "cto"
    ):
        raise RecallError("foreign_session")
    record = session_record.read_record(sid)
    if not record or record.get("profile_trusted") is not True or record.get("effective_profile_id") != "native_claude":
        raise RecallError("unverified_profile")
    transcript = Path(record["transcript_path"])
    if transcript.name != f"{sid}.jsonl":
        raise RecallError("foreign_transcript")
    if payload is not None and (
        payload.get("hook_event_name") != "SessionStart" or payload.get("source") not in {"compact", "resume"}
        or os.getenv("CLAUDE_PROJECT_DIR") != root or payload.get("transcript_path") != str(transcript)
        or payload.get("agent_id") or not isinstance(payload.get("cwd"), str)
        or not Path(payload["cwd"]).is_absolute() or not Path(payload["cwd"]).resolve().is_relative_to(root)
    ):
        raise RecallError("foreign_event")
    # Native startup and resume can omit model. Compact must independently
    # attest it, and every supplied observation must match the launch.
    requested = os.environ.get("LEARN_UKRAINIAN_REQUESTED_MODEL_ID", "").removesuffix("[1m]")
    if requested not in {"claude-opus-5-5", "claude-sonnet-5-5"}:
        raise RecallError("unverified_model")
    observed = record.get("observed_model_id", requested)
    if not isinstance(observed, str) or observed.removesuffix("[1m]") != requested:
        raise RecallError("unverified_model")
    if payload is not None and (payload["source"] == "compact" or "model" in payload):
        model = payload.get("model")
        if isinstance(model, dict):
            model = model.get("id")
        if not isinstance(model, str) or model.removesuffix("[1m]") != requested:
            raise RecallError("unverified_model")
    lease = lease_from_environment()
    if (lease.holder.agent != "claude" or lease.holder.harness != "claude-code"
            or stream_lane(lease.stream_id) != epic):
        raise RecallError("foreign_stream")
    launcher = "start-claude-cto.sh" if cto else "start-claude-driver.sh"
    bind_cto_capsule(lease, sid, launcher, bind=False)
    from lu_machinery.session_canary import shared_hydration

    try:
        # Validate the current Monitor lease, discarding the stream contents.
        shared_hydration._collect_stream_evidence(lease.stream_id, deadline=time.monotonic() + 2)
    except LookupError as exc:
        raise RecallError("inactive_generation") from exc
    binding = _digest(lease_digest(lease), requested)
    return Seat(sid, "cto" if cto else epic, lease.generation, binding, transcript, record)


def _read(fd: int, sid: str) -> dict:
    entry = read_unit(fd, f"{sid}.recall", max_bytes=_MAX_BYTES)
    if entry is None:
        return {}
    raw, mode = entry
    try:
        wrapper = json_depth.loads(raw, max_depth=8)
    except ValueError as exc:
        raise RecallError("corrupt_recall") from exc
    state = wrapper.get("state") if isinstance(wrapper, dict) else None
    if mode != 0o600 or not isinstance(state, dict) or wrapper.get("sha256") != _digest(sid, state):
        raise RecallError("corrupt_recall")
    return state


def _save(fd: int, seat: Seat, state: dict) -> None:
    data = json.dumps({"state": state, "sha256": _digest(seat.session, state)}).encode()
    if len(data) > _MAX_BYTES:
        raise RecallError("recall_too_large")
    write_unit(fd, f"{seat.session}.recall", data, mode=0o600)


@contextmanager
def _locked(seat: Seat):
    fd = open_unit_dir(session_record.sessions_dir())
    if fd is None:
        raise RecallError("session_unavailable")
    try:
        lock = safe_open_below(fd, f"{seat.session}.recall.lock", os.O_RDWR | os.O_CREAT)
        with os.fdopen(lock, "r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = _read(fd, seat.session)
            if state and state["binding"] != seat.binding:
                raise RecallError("foreign_generation")
            yield fd, state
    finally:
        os.close(fd)


def awaiting_score(sid: str) -> bool:
    """The wildcard driver hook must never supply a fresh board during recall."""
    if not session_record.validate_session_id(sid):
        return True
    fd = open_unit_dir(session_record.sessions_dir())
    if fd is None:
        return False
    try:
        return _read(fd, sid).get("status") in {"pending", "FAIL-HANDOFF", "unavailable", "backstop"}
    finally:
        os.close(fd)


def _note(lane: str) -> str:
    note = handoff_select.read_newest_handoff_note(lane)
    if not note:
        raise RecallError("handoff_unavailable")
    return _digest(note["id"], note["statement"])


def mint(seat: Seat, facts: list[str]) -> str:
    anchors = recall_core.freeze_judgments(facts)
    with _locked(seat) as (fd, state):
        if state and state["status"] not in {"ready", "PASS"}:
            raise RecallError("probe_frozen")
        state.update(binding=seat.binding, anchors=anchors, note=_note(seat.lane), status="ready")
        _save(fd, seat, state)
    return "Claude recall ready (10/10 facts frozen)."


def _journal(seat: Seat, state: dict) -> None:
    """Append-only. Group the opening and final observation by event, preferring final."""
    cli = handoff_select._driver_state_cli()
    if not cli:
        raise RecallError("journal_unavailable")
    event = state["event"]
    phase = "opened" if state["status"] == "pending" else "result"
    observation = {key: state[key] for key in ("event", "count", "status", "score", "context_tokens")}
    observation.update(
        lane=seat.lane,
        generation=seat.generation,
        session=_digest(seat.session),
        total=10,
        telemetry_kind="compact_recall",
    )
    body = json.dumps(observation, sort_keys=True)
    source_key = f"claude-compact:{event}:{phase}"
    env = {**os.environ, "LU_INBOX_WORKER": f"claude-{seat.lane}-{seat.session}"}
    result = run_command(
        [cli, "journal", "add", "--project", "fleet", "--type", "compact_recall", "--headline", "Claude compact recall",
         "--source-key", source_key, "--body", body],
        env=env,
        cwd=Path.cwd(), timeout_s=3,
    )
    if (
        result.returncode
        and ("invalid choice" in (result.stderr or "") or "SQLSTATE 23514" in (result.stderr or ""))
    ):
        # Compatibility fallback for older CLI wrappers or unmigrated DB constraints;
        # source_key and telemetry_kind keep these rows hidden from the default human journal feed.
        result = run_command(
            [cli, "journal", "add", "--project", "fleet", "--type", "note", "--headline", "Claude compact recall",
             "--source-key", source_key, "--body", body],
            env=env,
            cwd=Path.cwd(), timeout_s=3,
        )
    if result.returncode or not result.stdout.strip().isdigit():
        raise RecallError("journal_unavailable")


@contextmanager
def _transcript(seat: Seat):
    directory = open_unit_dir(seat.transcript.parent)
    if directory is None:
        raise RecallError("transcript_unavailable")
    try:
        with os.fdopen(safe_open_below(directory, seat.transcript.name, os.O_RDONLY), "rb") as handle:
            yield handle
    finally:
        os.close(directory)


def _measurement(seat: Seat, state: dict) -> int | str:
    # Native SessionStart precedes the compact_boundary write. Only consider
    # bytes appended since this hook, never a marker from a previous compact.
    with _transcript(seat) as handle:
        handle.seek(state["offset"])
        seen: dict[str, object] = {}
        tokens: object = None
        for line in handle.read(8 * 1024 * 1024).splitlines():
            if b'"compact_boundary"' not in line:
                continue
            row = json_depth.loads(line, max_depth=64)
            if not isinstance(row, dict) or row.get("type") != "system" or row.get("subtype") != "compact_boundary":
                continue
            if row.get("sessionId") != seat.session or row.get("isSidechain"):
                raise RecallError("foreign_boundary")
            if not isinstance(row.get("uuid"), str):
                raise RecallError("invalid_boundary")
            try:
                key = str(uuid.UUID(row["uuid"]))
            except ValueError as exc:
                raise RecallError("invalid_boundary") from exc
            metadata = row.get("compactMetadata")
            tokens = metadata.get("preTokens") if isinstance(metadata, dict) else None
            if seen and seen != {key: tokens}:
                raise RecallError("ambiguous_boundary")
            seen[key] = tokens
    if seen and type(tokens) is int and tokens > 0:
        return tokens
    measured: int | str = state["context_tokens"]
    return measured


def _questions(event: str) -> str:
    questions = "\n".join(f"{i}. {q}" for i, q in enumerate(recall_core.JUDGMENT_QUESTIONS, 1))
    return (
        "CLAUDE COMPACT RECALL. Before any other tool or fresh state, answer from memory. "
        "Do not reread notes, tracker, stream, transcript or inbox. As your first action feed a JSON array "
        "of ten strings on stdin via a quoted heredoc to this command.\n"
        f'"$LU_PYTHON" -I -m lu_machinery.session_canary.claude_lane score --event {event}\n'
        "Use the same short position | subject | reason phrases as at mint (go/hold/stop/wait/active/none). "
        "Omit identifiers. Use an empty string for an unknown answer. Only PASS permits recovery reads.\n"
        + questions
    )


def issue(seat: Seat, payload: dict) -> str:
    if payload.get("source") != "compact":
        raise RecallError("foreign_event")
    prompt = payload.get("prompt_id")
    with _transcript(seat) as handle:
        offset = handle.seek(0, os.SEEK_END)
    if prompt is not None and (not isinstance(prompt, str) or not session_record.validate_session_id(prompt)):
        raise RecallError("invalid_prompt")
    event = _digest(seat.session, seat.binding, prompt or offset)
    with _locked(seat) as (fd, state):
        seen = state.setdefault("events", [])
        if event in seen:
            if event == state["event"] and state["status"] == "pending":
                _journal(seat, state)
                return _questions(event)
            raise RecallError("duplicate_event")
        if state.get("status", "ready") not in {"ready", "PASS"}:
            raise RecallError("unresolved_recall")
        seen.append(event)
        used = payload.get("context_tokens")
        if type(used) is not int or used <= 0:
            at = seat.record.get("observed_context_used_at_epoch")
            fresh = at and 0 <= time.time() - at <= 300 and at > state.get("opened", 0)
            used = seat.record.get("observed_context_used_tokens") if fresh else None
        state.update(binding=seat.binding, event=event, count=len(seen), offset=offset,
                     status="pending", score=_UNKNOWN, context_tokens=used or _UNKNOWN, opened=time.time())
        _save(fd, seat, state)
        _journal(seat, state)
        return _questions(event)


def score(seat: Seat, event: str, answers: list[str]) -> tuple[int, str]:
    with _locked(seat) as (fd, state):
        if not state or event != state.get("event"):
            raise RecallError("foreign_event")
        if state["status"] != "pending":
            raise RecallError("duplicate_score")
        state["context_tokens"] = _measurement(seat, state)
        if not state.get("anchors") or state["note"] != _note(seat.lane):
            state["status"] = "unavailable"
        else:
            state["score"], state["status"] = recall_core.score_judgments(state["anchors"], answers)
            limit = get_profile("native_claude").get("compact_count_backstop", 0)
            if limit and state["count"] >= limit and state["status"] == "PASS":
                state["status"] = "backstop"
        # Freeze the decision before publishing. A lost journal acknowledgment
        # can never grant a second attempt against the same probe.
        status = state["status"]
        state["status"] = "unavailable"
        _save(fd, seat, state)
        state["status"] = status
        _journal(seat, state)
        _save(fd, seat, state)
        if status == "PASS":
            return 0, (f"PASS {state['score']}/10. Keep this seat. Run lu-driver-state render --lane {seat.lane} "
                       f"and lu-driver-state check --lane {seat.lane}. Reconcile the newest note, lease and workers.")
        if status == "unavailable":
            raise RecallError("missing_or_stale_probe")
        action = ("Follow the CTO skill handoff procedure. Finish with lu-start-cto --restart." if seat.lane == "cto"
                  else "Use the existing thread-rollover handoff procedure and end the turn.")
        return 2, f"{status} {state['score']}/10. Stop driving. {action} Leave the lease to the launcher."


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Use only in the active Claude CTO or coordinator session.
Examples:
  "$LU_PYTHON" -I -m lu_machinery.session_canary.claude_lane mint < private-facts.json
  "$LU_PYTHON" -I -m lu_machinery.session_canary.claude_lane score --event EVENT < private-answers.json
Outputs: private session commitments and aggregate observations in the driver journal.
Exit codes: 0 ready, hook JSON or PASS, 1 unverified, 2 handover or invalid arguments.
Related: thread-rollover references/health.md, Claude judgment recall.
""",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("mint", help="Freeze ten private judgments from JSON stdin after reconciliation.")
    commands.add_parser("compact", help="Read the native SessionStart compact event on stdin.")
    commands.add_parser("resume", help="Repeat a pending recall before any resume snapshot.")
    commands.add_parser("score", help="Score ten recalled judgments from JSON stdin.").add_argument(
        "--event", required=True, help="The 64-character event digest in this compact's SessionStart prompt."
    )
    args = parser.parse_args()
    rc = 0
    try:
        raw = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise RecallError("oversized_input")
        data = json_depth.loads(raw, max_depth=16)
        if args.command in {"compact", "resume"}:
            if not isinstance(data, dict) or data.get("source") != args.command:
                raise RecallError("invalid_event")
            if args.command == "resume" and not awaiting_score(data["session_id"]):
                return 0
            seat = _seat(data)
            if args.command == "resume":
                with _locked(seat) as (_, state):
                    if state.get("status") != "pending":
                        raise RecallError("unresolved_recall")
                    _journal(seat, state)
                    message = _questions(state["event"])
            else:
                message = issue(seat, data)
            session_record.append_to_env_file(seat.record)
        else:
            if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
                raise RecallError("invalid_answers")
            seat = _seat(None)
            if args.command == "mint":
                message = mint(seat, data)
            else:
                rc, message = score(seat, args.event, data)
    except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, RecallError) else "invalid_or_unavailable_evidence"
        message = f"CLAUDE_RECALL_UNVERIFIED ({reason}). Stop driving. Do not read fresh state or change the lease."
        rc = 1
    if args.command in {"compact", "resume"}:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}}))
        return 0
    print(message)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

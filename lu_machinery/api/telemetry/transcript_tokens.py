"""Read current context size from Claude, Codex and AGY session records."""

from __future__ import annotations

import errno
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.lib.session_record import (
    CompactionEvent,
    CompactionSummary,
    canonical_state_root,
    parse_claude_compactions,
    read_record,
    usage_input_tokens,
    validate_session_id,
)
from lu_machinery.ops.digest_codex_rollout import subscription_homes


@dataclass(frozen=True, slots=True)
class TranscriptTelemetry:
    """Context-window telemetry derived from assistant usage records."""

    tokens: int
    prev_tokens: int | None
    turn: int | None
    transcript_path: Path
    compaction_count: int = 0
    last_compact_pre_tokens: int | None = None
    last_compact_post_tokens: int | None = None
    last_post_compact_base_tokens: int | None = None
    compaction_history: tuple[CompactionEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class ContextOccupancy:
    """One session's current context size. ``tokens`` is None, never 0, when unknown; ``reason`` says why."""

    tokens: int | None
    reason: str | None = None
    observed_at: float | None = None
    prev_tokens: int | None = None
    samples: int = 0
    window_tokens: int | None = None  # only when the session file reports it


class _Sample(NamedTuple):
    """One event's effect on the reading: a size, or the reason the size is now unknown."""

    tokens: int | None
    reason: str | None = None
    at: float | None = None
    session: str | None = None
    window: int | None = None


# The context status line's freshness bound (cto_report._CONTEXT_MAX_AGE_S).
CONTEXT_SAMPLE_MAX_AGE_S = 300.0
_CLOCK_SLACK_S = 60.0

_NON_ALNUM = re.compile(r"[^A-Za-z0-9]")


def parse_transcript_tokens(path: Path, *, session_id: str | None = None) -> TranscriptTelemetry | None:
    """Return latest and previous assistant context totals from a JSONL transcript."""
    latest: int | None = None
    previous: int | None = None
    turn = 0

    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    obj = json_depth.loads(line, max_depth=512)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "assistant":
                    continue
                message = obj.get("message")
                if not isinstance(message, dict):
                    continue
                usage = message.get("usage")
                if not isinstance(usage, dict):
                    continue
                tokens = usage_input_tokens(usage)
                if tokens <= 0:
                    continue
                previous = latest
                latest = tokens
                turn += 1
    except OSError:
        return None

    if latest is None:
        return None
    compactions = parse_claude_compactions(path, session_id=session_id)
    return TranscriptTelemetry(
        tokens=latest,
        prev_tokens=previous,
        turn=turn or None,
        transcript_path=path,
        compaction_count=compactions.compaction_count if compactions is not None else 0,
        last_compact_pre_tokens=compactions.last_pre_tokens if compactions is not None else None,
        last_compact_post_tokens=compactions.last_post_tokens if compactions is not None else None,
        last_post_compact_base_tokens=(
            compactions.last_post_compact_base_tokens if compactions is not None else None
        ),
        compaction_history=compactions.history if compactions is not None else (),
    )


def _event_time(event: dict[str, Any], key: str = "timestamp") -> float | None:
    try:
        moment = datetime.fromisoformat(event[key])
    except (KeyError, TypeError, ValueError):
        return None
    return moment.timestamp() if moment.tzinfo is not None else None


def _size(*counts: object) -> int | None:
    """The sum of exact non-negative integer counters, or None when any is missing or malformed."""
    total = 0
    for count in counts:
        if type(count) is not int or count < 0:
            return None
        total += count
    return total


def _claude_sample(event: dict[str, Any], _session: str | None) -> _Sample | None:
    """Claude transcript or ``stream-json`` output. Subagent messages are not this session's context."""
    if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
        return _Sample(None, "compacted_since_sample")
    if event.get("type") != "assistant" or event.get("isSidechain") or event.get("parent_tool_use_id") is not None:
        return None
    message = event.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict):
        return None
    tokens = usage_input_tokens(usage)
    # A locally written (synthetic) message reports zero usage and measures nothing.
    return _Sample(tokens, at=_event_time(event), session=event.get("session_id") or event.get("sessionId")) if tokens else None


def _codex_sample(event: dict[str, Any], session: str | None) -> _Sample | None:
    """Codex rollout. ``last_token_usage`` is the latest request; ``total_token_usage`` is cumulative."""
    if event.get("type") == "compacted":
        return _Sample(None, "compacted_since_sample")
    payload = event.get("payload")
    if event.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if info is None:  # a rate-limit update without a measurement
        return None
    last = info.get("last_token_usage") if isinstance(info, dict) else None
    tokens = _size(last.get("input_tokens")) if isinstance(last, dict) else None
    window = info.get("model_context_window") if isinstance(info, dict) else None
    if not tokens or (window is not None and (type(window) is not int or tokens > window)):
        return _Sample(None, "ambiguous_sample")
    return _Sample(tokens, at=_event_time(event), session=session, window=window)


def _agy_sample(event: dict[str, Any], session: str | None) -> _Sample | None:
    """AGY ``stream-json`` output. Each step's ``usage`` is one request and its input excludes cache reads.

    The terminal ``result.usage`` sums every request, so it never measures current context.
    """
    step = event.get("step_update")
    if event.get("event") != "step_update" or not isinstance(step, dict) or step.get("usage") is None:
        return None
    if session is not None and step.get("conversation_id") not in (None, session):
        return None  # a subagent's own conversation
    usage = step["usage"]
    tokens = _size(usage.get("input_tokens"), usage.get("cache_read_tokens")) if isinstance(usage, dict) else None
    return _Sample(tokens, session=session) if tokens else _Sample(None, "ambiguous_sample")


def _agy_transcript_sample(event: dict[str, Any], session: str | None) -> _Sample | None:
    """AGY native ``transcript.jsonl`` record.

    Real AGY transcripts may omit token usage keys on ``PLANNER_RESPONSE`` rows (carrying only
    step metadata and ``created_at``); those rows yield ``None`` so callers can fall back to
    ``stdout.log``. When token usage keys are present on a done ``PLANNER_RESPONSE``, they must
    parse cleanly or fail closed as ``ambiguous_sample``.
    """
    if (
        event.get("source") != "MODEL"
        or event.get("type") != "PLANNER_RESPONSE"
        or event.get("status") != "DONE"
    ):
        return None
    usage = event.get("usage")
    if isinstance(usage, dict):
        source: dict[str, Any] = usage
        has_usage = "input_tokens" in usage or "cache_read_tokens" in usage
    elif "usage" in event and usage is not None:
        return _Sample(None, "ambiguous_sample")
    else:
        source = event
        has_usage = "input_tokens" in event or "cache_read_tokens" in event
    if not has_usage:
        return None
    tokens = _size(source.get("input_tokens"), source.get("cache_read_tokens"))
    if not tokens:
        return _Sample(None, "ambiguous_sample")
    return _Sample(tokens, at=_event_time(event, "created_at"), session=session)


def _codex_session(event: dict[str, Any]) -> object:
    payload = event.get("payload")
    return payload.get("id") if event.get("type") == "session_meta" and isinstance(payload, dict) else None


def _agy_session(event: dict[str, Any]) -> object:
    return event.get("conversation_id") if event.get("event") == "init" else None


class _Harness(NamedTuple):
    sample: Callable[[dict[str, Any], str | None], _Sample | None]
    session: Callable[[dict[str, Any]], object] | None
    markers: tuple[bytes, ...]  # every record that matters holds one; the rest are not parsed


_HARNESSES = {
    "claude": _Harness(_claude_sample, None, (b'"usage"', b'"compact_boundary"')),
    "codex": _Harness(_codex_sample, _codex_session, (b'"token_count"', b'"compacted"', b'"session_meta"')),
    "agy": _Harness(_agy_sample, _agy_session, (b'"usage"', b'"init"')),
    "agy_transcript": _Harness(_agy_transcript_sample, None, (b'"PLANNER_RESPONSE"',)),
}


def agy_transcript_path(conversation_id: str, state_dir: Path) -> Path | None:
    """Native AGY ``transcript.jsonl`` path for one validated conversation below ``state_dir``."""
    if not validate_session_id(conversation_id):
        return None
    return state_dir / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def _open_no_follow(path: Path, *, trusted_root: Path | None = None) -> int:
    """Open ``path`` read-only without following symlinks at the leaf or below ``trusted_root``.

    Propagates ``FileNotFoundError`` when a component does not exist and raises ``UnsafeEntryError``
    when any checked directory or file component is a symlink, wrong type, outside ``trusted_root``,
    or not owned by the current user.
    """
    if trusted_root is not None:
        if trusted_root.is_symlink():
            raise UnsafeEntryError
        try:
            rel = path.relative_to(trusted_root)
        except ValueError:
            raise UnsafeEntryError from None
        if not rel.parts or ".." in rel.parts:
            raise UnsafeEntryError
        root = trusted_root.resolve()
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            for part in rel.parts[:-1]:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=dir_fd,
                    )
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise UnsafeEntryError from None
                    raise
                os.close(dir_fd)
                dir_fd = next_fd
            return safe_open_below(dir_fd, rel.parts[-1], os.O_RDONLY)
        finally:
            os.close(dir_fd)
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise UnsafeEntryError from None
        raise
    try:
        return safe_open_below(dir_fd, path.name, os.O_RDONLY)
    finally:
        os.close(dir_fd)


def _read_occupancy_handle(
    handle: BinaryIO,
    reader: _Harness,
    harness: str,
    *,
    session_id: str | None = None,
    now: float | None = None,
    max_age_s: float = CONTEXT_SAMPLE_MAX_AGE_S,
) -> ContextOccupancy:
    latest, previous, samples = _Sample(None, "no_sample"), None, 0
    sessions: set[str] = set()
    session: str | None = session_id if harness == "agy_transcript" else None
    for line in handle:
        if not line.endswith(b"\n"):
            break  # still being written
        record = line.strip()
        if not record:
            continue
        whole = record.startswith(b"{") and record.endswith(b"}")
        if whole and not any(marker in record for marker in reader.markers):
            continue
        try:
            event = json_depth.loads(record, max_depth=512) if whole else None
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            latest = _Sample(None, "unreadable_record")
            continue
        if session is None and reader.session is not None and isinstance(found := reader.session(event), str):
            session = found
        sample = reader.sample(event, session)
        if sample is None:
            continue
        if sample.tokens is not None:
            previous, samples = latest.tokens, samples + 1
            if isinstance(sample.session, str):
                sessions.add(sample.session)
        latest = sample
    modified = os.fstat(handle.fileno()).st_mtime
    if latest.tokens is None:
        return ContextOccupancy(None, latest.reason)
    if len(sessions) != 1 or (session_id is not None and sessions != {session_id}):
        return ContextOccupancy(None, "ambiguous_session")
    at = modified if harness == "agy" else latest.at
    current = time.time() if now is None else now
    if at is None or at > current + _CLOCK_SLACK_S:
        return ContextOccupancy(None, "undated_sample")
    if current - at > max_age_s:
        return ContextOccupancy(None, "stale_sample", at)
    return ContextOccupancy(latest.tokens, None, at, previous, samples, latest.window)


def read_agy_transcript_occupancy(
    conversation_id: str,
    state_dir: Path,
    *,
    trusted_root: Path | None = None,
    now: float | None = None,
    max_age_s: float = CONTEXT_SAMPLE_MAX_AGE_S,
) -> ContextOccupancy | None:
    """Safely read one AGY native ``transcript.jsonl`` without following symlinks.

    Returns ``None`` only when the transcript (or an ancestor below ``trusted_root``) does not exist
    so callers may fall back to ``stdout.log``. Any symlink, non-regular file, or I/O failure returns
    a fail-closed ``ContextOccupancy(None, "transcript_unavailable")``.
    """
    transcript = agy_transcript_path(conversation_id, state_dir)
    if transcript is None:
        return ContextOccupancy(None, "ambiguous_session")
    anchor = trusted_root if trusted_root is not None else state_dir
    try:
        fd = _open_no_follow(transcript, trusted_root=anchor)
    except FileNotFoundError:
        return None
    except OSError:
        return ContextOccupancy(None, "transcript_unavailable")
    try:
        with os.fdopen(fd, "rb") as handle:
            return _read_occupancy_handle(
                handle,
                _HARNESSES["agy_transcript"],
                "agy_transcript",
                session_id=conversation_id,
                now=now,
                max_age_s=max_age_s,
            )
    except OSError:
        return ContextOccupancy(None, "transcript_unavailable")


def read_context_occupancy(
    path: Path, harness: str, *, session_id: str | None = None, now: float | None = None,
    max_age_s: float = CONTEXT_SAMPLE_MAX_AGE_S, trusted_root: Path | None = None,
) -> ContextOccupancy:
    """Read one native session file's current context size, failing closed to a named unknown.

    The latest measurement wins. A compaction, a malformed measurement or an unreadable record after it
    makes the size unknown until the next measurement. AGY events carry no time, so the stream's last
    write dates them.
    """
    if (reader := _HARNESSES.get(harness)) is None:
        return ContextOccupancy(None, "unsupported_harness")
    if harness == "agy_transcript" and (session_id is None or not validate_session_id(session_id)):
        return ContextOccupancy(None, "ambiguous_session")
    try:
        if harness == "agy_transcript" or trusted_root is not None:
            fd = _open_no_follow(path, trusted_root=trusted_root)
            with os.fdopen(fd, "rb") as handle:
                return _read_occupancy_handle(
                    handle, reader, harness, session_id=session_id, now=now, max_age_s=max_age_s,
                )
        with path.open("rb") as handle:
            return _read_occupancy_handle(
                handle, reader, harness, session_id=session_id, now=now, max_age_s=max_age_s,
            )
    except OSError:
        return ContextOccupancy(None, "transcript_unavailable")


def codex_rollout_paths(thread_id: str, homes: Iterable[Path]) -> list[Path]:
    """Every rollout file of one Codex thread below ``homes``."""
    if not validate_session_id(thread_id):
        return []
    found = {path.resolve() for home in homes for path in (home / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl")}
    return sorted(found)


def codex_session_occupancy(session: str) -> tuple[Path, ContextOccupancy] | None:
    """Current context of a Codex session in a subscription home, or None when no rollout names it."""
    paths = codex_rollout_paths(session, subscription_homes())
    if not paths:
        return None
    if len(paths) > 1:
        return paths[0], ContextOccupancy(None, "ambiguous_session")
    return paths[0], read_context_occupancy(paths[0], "codex", session_id=session)


def _claude_project_dir_name(project_root: Path) -> str:
    """Claude Code's directory name for a project: every non-alphanumeric character becomes ``-``.

    Claude Code shortens a name over 200 characters with a hash suffix; such a checkout
    resolves no transcript here, so its telemetry stays unknown rather than guessed.
    """
    return _NON_ALNUM.sub("-", str(project_root.resolve()))


def _claude_projects_dir() -> Path:
    """The Claude projects directory: ``$CLAUDE_CONFIG_DIR/projects``, else ``~/.claude/projects``."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(config) / "projects"


def _newest_jsonl(paths: list[Path]) -> Path | None:
    candidates = [p for p in paths if p.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime, str(p)))


def read_session_record(project_root: Path, session: str) -> dict[str, Any] | None:
    """Read one session from the primary checkout shared by linked worktrees."""
    return read_record(session, state_root=canonical_state_root(project_root))


def resolve_transcript_paths(project_root: Path, *, session: str | None = None) -> list[Path]:
    """Resolve candidate Claude transcript paths for this checkout.

    When ``session`` is given, resolve from the SessionStart runtime record first.
    Otherwise fall back to resolving EXACTLY
    ``<projects>/<flat-root>/<session>.jsonl`` with no fallback
    globs and no cross-checkout scan.

    When ``session`` is omitted, honour ``LEARN_UKRAINIAN_TRANSCRIPT_PATH`` /
    ``CLAUDE_TRANSCRIPT_PATH`` (server-global test hook) then scan only the
    checkout's own project dir. ``<projects>`` is :func:`_claude_projects_dir`.
    """
    if session:
        # SessionStart's official path is authoritative. A corrupt record must
        # stay loud instead of silently selecting a different transcript.
        rec = read_session_record(project_root, session)
        if rec and rec.get("transcript_path"):
            path = Path(rec["transcript_path"])
            return [path] if path.is_file() else []

        exact = _claude_projects_dir() / _claude_project_dir_name(project_root) / f"{session}.jsonl"
        return [exact] if exact.is_file() else []

    explicit = os.environ.get("LEARN_UKRAINIAN_TRANSCRIPT_PATH") or os.environ.get("CLAUDE_TRANSCRIPT_PATH")
    if explicit:
        path = Path(explicit).expanduser()
        return [path] if path.is_file() else []

    candidates: list[Path] = []
    exact_dir = _claude_projects_dir() / _claude_project_dir_name(project_root)
    if exact_dir.is_dir():
        candidates.extend(exact_dir.glob("*.jsonl"))

    unique = {path.resolve(): path for path in candidates if path.is_file()}
    return sorted(
        unique.values(),
        key=lambda p: (p.stat().st_mtime, str(p)),
        reverse=True,
    )


def resolve_transcript_path(
    project_root: Path,
    *,
    session: str | None = None,
) -> Path | None:
    """Resolve the newest Claude transcript path for this checkout."""
    return _newest_jsonl(resolve_transcript_paths(project_root, session=session))


def session_context_telemetry(
    project_root: Path,
    session: str,
) -> TranscriptTelemetry | None:
    """Resolve and parse telemetry for one explicit session transcript."""
    for path in resolve_transcript_paths(project_root, session=session):
        telemetry = parse_transcript_tokens(path, session_id=session)
        if telemetry is not None:
            return telemetry
    if (codex := codex_session_occupancy(session)) is not None and codex[1].tokens is not None:
        return TranscriptTelemetry(codex[1].tokens, codex[1].prev_tokens, codex[1].samples, codex[0])
    return None


def session_compaction_telemetry(
    project_root: Path,
    session: str,
    *,
    state_root: Path | None = None,
) -> CompactionSummary | None:
    """Resolve and parse Claude compaction history for one explicit session."""
    resolved_root = state_root if state_root is not None else canonical_state_root(project_root)
    record = read_record(session, state_root=resolved_root)
    if record and isinstance(record.get("transcript_path"), str):
        candidate = Path(record["transcript_path"])
        if candidate.is_file():
            return parse_claude_compactions(candidate, session_id=session)
    exact = _claude_projects_dir() / _claude_project_dir_name(project_root) / f"{session}.jsonl"
    if exact.is_file():
        return parse_claude_compactions(exact, session_id=session)
    return None


def current_context_telemetry(project_root: Path) -> TranscriptTelemetry | None:
    """Resolve and parse the current transcript telemetry, if available."""
    for path in resolve_transcript_paths(project_root):
        telemetry = parse_transcript_tokens(path)
        if telemetry is not None:
            return telemetry
    return None

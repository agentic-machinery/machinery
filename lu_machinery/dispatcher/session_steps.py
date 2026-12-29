"""Read-only dispatcher timeline. Only fixed labels may leave the provider event parser."""

import os
import re
from collections.abc import Iterator
from typing import Any

from lu_machinery.common import json_depth, task_log_io
from lu_machinery.dispatcher import session_retention, store

_TOOLS = {
    "Read": "read file", "view_file": "read file", "list_dir": "list directory",
    "Edit": "edit file", "Write": "write file", "write_to_file": "write file",
    "replace_file_content": "edit file", "multi_replace_file_content": "edit file",
    "Glob": "find files", "find_by_name": "find files", "Grep": "search files", "grep_search": "search files",
    "WebSearch": "web search", "search_web": "web search", "WebFetch": "web fetch",
    "call_mcp_tool": "MCP call", "mcp_tool_call": "MCP call", "web_search": "web search",
    "file_change": "file change", "apply_patch": "file change", "agent_message": "agent message",
    "collab_tool_call": "agent collaboration", "todo_list": "update plan", "Agent": "delegate",
}
# Classify common command prefixes only. No path, parameter, output or arbitrary executable is printable.
_COMMAND = re.compile(
    r"""\s*(?:(?:/\S*/)?(?:ba|z)?sh -l?c ['"])?(?:\S*/)?(?:python[\d.]* -m )?"""
    r"(git (?:status|diff|log|show|add|commit|push|fetch|checkout|switch)|pytest|ruff|mypy|rg|cat|ls)\b"
)
_MAX_STEPS = 20_000  # not-a-parameter: bound buffered output before the stream integrity check
_MAX_EVENT_BYTES = 4 * 1024 * 1024  # not-a-parameter: bound JSON allocation for one provider event


def _tool(name: object, args: object) -> str:
    if name in ("Bash", "run_command", "exec_command", "command_execution"):
        if isinstance(args, dict):
            command = args.get("command") or args.get("cmd") or args.get("CommandLine")
            if isinstance(command, str) and (match := _COMMAND.match(command)):
                return match[1]
        return "command"
    if isinstance(name, str) and name.startswith("mcp__"):
        return "MCP call"
    return _TOOLS.get(name, "tool") if isinstance(name, str) else "tool"


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def observed_session(agent: str, event: dict) -> object:
    if agent == "agy":
        kind = event.get("event")
        nested = _object(event.get(kind)) if kind in ("init", "result") else {}
        return event.get("conversation_id") or nested.get("conversation_id")
    return event.get("thread_id" if agent == "codex" else "session_id")


def _steps(agent: str, event: dict, session_id: object, review: bool) -> Iterator[str]:
    kind = event.get("event" if agent == "agy" else "type")
    if review:
        # A bound review keeps normalized calls instead of a provider stream.
        if "arguments" in event and "name" in event:
            yield _tool(event["name"], event["arguments"])
        return
    observed = observed_session(agent, event)
    if session_id and observed and observed != session_id:
        raise ValueError("provider stream does not match the recorded session")

    if agent == "agy":
        step = _object(event.get("step_update"))
        state = step.get("state")
        if kind == "step_update" and step.get("tool_name"):
            action = _tool(step["tool_name"], _object(step.get("tool_info")).get("parameters"))
            if state in ("ACTIVE", "RUNNING"):
                yield f"{action} started"
            elif state in ("ERROR", "FAILED", "CANCELLED", "CANCELED"):
                yield f"{action} failed" if state in ("ERROR", "FAILED") else f"{action} cancelled"
            elif state == "DONE":
                yield f"{action} completed"
        elif kind == "result":
            result = _object(event.get("result"))
            yield "result received" if result.get("status") == "SUCCESS" and not result.get("error") else "result failed"
        elif kind == "error":
            yield "provider error"
    elif agent == "codex":
        item = _object(event.get("item"))
        item_type = item.get("type")
        if kind in ("item.started", "item.completed") and isinstance(item_type, str) and item_type != "reasoning":
            action = _tool(item_type, item)
            if kind == "item.started":
                yield f"{action} started"
            elif item.get("status") == "failed" or item.get("exit_code") not in (0, None):
                yield f"{action} failed"
            else:
                yield f"{action} completed"
        elif kind in ("turn.started", "turn.completed", "turn.failed", "error"):
            yield kind.replace(".", " ")
    else:
        content = _object(event.get("message")).get("content")
        if kind in ("assistant", "user") and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    yield _tool(block.get("name"), block.get("input")) + " started"
                elif block.get("type") == "tool_result":
                    yield "tool failed" if block.get("is_error") else "tool completed"
                elif block.get("type") == "text" and kind == "assistant":
                    yield "agent message"
        elif kind == "result":
            yield "result failed" if event.get("is_error") else "result received"
        elif kind == "error":
            yield "provider error"


def timeline(task_id: str, nonce: str | None) -> str:
    """Use the dispatcher's own stream, including imported peer stdout, never a record-supplied path."""
    record = store.read(task_id, nonce)
    if not record or record.get("task_id") != task_id or not isinstance(record.get("run_nonce"), str):
        raise ValueError("invalid task identity")
    status, agent = record.get("status"), record.get("agent")
    if not isinstance(status, str) or status not in store.TERMINAL:
        raise ValueError("session inspection requires an ended task")
    if not isinstance(agent, str) or agent not in session_retention.SUPPORTED_PROVIDERS:
        raise ValueError("session inspection requires a Gemini, Codex or Claude task")
    session_id = _object(record.get("session")).get("id")
    lines = [f"{agent} ({status})"]
    for event in events(record):
        for step in _steps(agent, event, session_id, bool(record.get("review_attempt"))):
            if len(lines) > _MAX_STEPS:
                raise ValueError("too many session steps to display")
            lines.append(f"{len(lines)}. {step}")
    if len(lines) == 1:
        raise ValueError("no recognizable session steps recorded")
    # Do not publish a timeline if the task name changed hands during the read.
    store.read(task_id, record["run_nonce"])
    return "\n".join(lines)


def events(record: dict, *, strict: bool = False) -> Iterator[dict]:
    """Read the exact run's bounded, canonical log, including a compressed peer import."""
    task_id = record["task_id"]
    try:
        started = task_log_io.run_not_before(record)
    except OverflowError:
        started = None
    if started is None:
        raise ValueError("cannot verify the run start time")
    stdout, _ = store.name_stream_logs({}, store.record_path(task_id))
    if _object(record.get("log_paths")).get("stdout") != str(stdout.absolute()):
        raise ValueError("task record does not name its own stdout log")
    try:
        logs = os.open(stdout.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            stream = task_log_io.open_task_log_below(
                logs, stdout.name, max_bytes=session_retention.MAX_SESSION_BYTES, not_before=started,
            )
        finally:
            os.close(logs)
        with stream:
            if stream.mtime_ns < int(started.timestamp() * 1_000_000_000):
                raise ValueError("provider stream predates this run")
            while raw := stream.readline(_MAX_EVENT_BYTES + 1):
                if len(raw) > _MAX_EVENT_BYTES:
                    raise ValueError("provider event too large to inspect")
                try:
                    event = json_depth.loads(raw, max_depth=json_depth.MAX_DEPTH_CEILING)
                except (ValueError, RecursionError):
                    if strict:
                        raise ValueError("continue_context_unknown") from None
                    continue  # interrupted providers can leave an incomplete last event
                yield _object(event)
    except OSError:
        raise ValueError("session activity unavailable: missing, unsafe, stale, oversized or damaged task log") from None

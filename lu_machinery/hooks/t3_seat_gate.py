"""Claude's read-only T3 seat check for UserPromptSubmit and PreToolUse."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.session_streams import SessionState, SessionStreamDatabase, SessionStreamStore, t3_hooks
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_streams.model import parse_timestamp, utc_now
from lu_machinery.session_streams.store import LeaseConflictError
from lu_machinery.session_streams.t3_code import MODE, holder, timing

DENIED = "This Claude session cannot confirm that it holds the seat."


class ToolDenied(LeaseConflictError):
    """Only fixed, user-facing reasons may leave the hook."""


def check(
    store: SessionStreamStore, stream: str, env: Mapping[str, str], payload: dict, now: datetime, mode: str = MODE
) -> None:
    if payload["hook_event_name"] not in ("UserPromptSubmit", "PreToolUse"):
        raise ValueError("unexpected hook")
    expected = lease_from_environment({key: value for key, value in env.items() if key.startswith("SESSION_STREAM_")})
    if expected.stream_id != stream or expected.holder != holder(env["T3CODE_THREAD_ID"], payload["session_id"]):
        raise LeaseConflictError("wrong seat or session")
    with store._read_snapshot() as connection:
        row = store._require_current_lease(connection, expected, require_valid_at=now)
        if row["session_state"] != SessionState.OPEN or parse_timestamp(row["heartbeat_at"]) > now:
            raise LeaseConflictError("seat is not open")
        if payload["hook_event_name"] == "PreToolUse":
            # T3 can change the mode of a living Claude. The launcher names the one in which it started this seat.
            if payload["permission_mode"] != mode:
                raise ToolDenied("The rights of this coordinator were changed after its start. Start a fresh session.")
            tool = payload["tool_name"]
            if not isinstance(tool, str) or not tool:
                raise ValueError("tool name required")
            name = tool.rsplit("__", 1)[-1]
            if name == "delegate_task":
                raise ToolDenied("A T3 Code coordinator cannot delegate tasks that would stop with its own turn.")
            if name == "t3_thread_organize" and payload["tool_input"]["action"] == "archive":
                target = payload["tool_input"]["threadId"]
                if not isinstance(target, str) or not target:
                    raise ValueError("thread identity required")
                if connection.execute(
                    "SELECT 1 FROM stream_leases WHERE holder_kind = 'app_thread' AND state = 'active' "
                    "AND holder_task_id = ? LIMIT 1",
                    (target.removeprefix("mcp:").lower(),),
                ).fetchone():
                    raise ToolDenied("A conversation holding a seat cannot be archived from this session.")


def main(argv: list[str] | None = None) -> int:
    try:
        path, stream, folder, expected, mode = sys.argv[1:] if argv is None else argv
        if not Path(path).is_absolute():
            raise ValueError("absolute store path required")
        if t3_hooks.digest(Path(folder)) != expected:
            raise ToolDenied("The checks of this repository were changed after the start of this session.")
        store = SessionStreamStore(SessionStreamDatabase(path))
        check(store, stream, os.environ, json_depth.load(sys.stdin, max_depth=timing()["json_depth"]), utc_now(), mode)
    except ToolDenied as exc:
        print(exc, file=sys.stderr)
        return 2
    except RuntimeError, ValueError, LookupError, TypeError, OSError, sqlite3.Error:
        print(DENIED, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

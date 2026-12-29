"""Claude's read-only T3 seat check for UserPromptSubmit and PreToolUse."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.session_streams import SessionState, SessionStreamDatabase, SessionStreamStore
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_streams.model import parse_timestamp, utc_now
from lu_machinery.session_streams.store import LeaseConflictError
from lu_machinery.session_streams.t3_code import holder

DENIED = "This Claude session cannot confirm that it holds the seat."


def check(store: SessionStreamStore, stream: str, env: Mapping[str, str], payload: dict, now: datetime) -> None:
    if payload["hook_event_name"] not in ("UserPromptSubmit", "PreToolUse"):
        raise ValueError("unexpected hook")
    expected = lease_from_environment({key: value for key, value in env.items() if key.startswith("SESSION_STREAM_")})
    if expected.stream_id != stream or expected.holder != holder(env["T3CODE_THREAD_ID"], payload["session_id"]):
        raise LeaseConflictError("wrong seat or session")
    with store._read_snapshot() as connection:
        row = store._require_current_lease(connection, expected, require_valid_at=now)
        if row["session_state"] != SessionState.OPEN or parse_timestamp(row["heartbeat_at"]) > now:
            raise LeaseConflictError("seat is not open")


def main(argv: list[str] | None = None) -> int:
    try:
        path, stream = sys.argv[1:] if argv is None else argv
        if not Path(path).is_absolute():
            raise ValueError("absolute store path required")
        store = SessionStreamStore(SessionStreamDatabase(path))
        check(store, stream, os.environ, json_depth.load(sys.stdin, max_depth=64), utc_now())
    except RuntimeError, ValueError, LookupError, TypeError, OSError, sqlite3.Error:
        print(DENIED, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

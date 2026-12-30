"""Claude's read-only T3 seat check for UserPromptSubmit and PreToolUse.

With ``--only-questions`` this module stands between T3 Code and the CTO's Claude instead. Questions to the owner and
requests for permission use the same line of T3 Code. A hook cannot keep them apart, because Claude asks T3 Code at
the same moment as the hook, and a quick click would win.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from queue import SimpleQueue
from threading import Event, Thread

from lu_machinery.common import json_depth
from lu_machinery.session_streams import SessionState, SessionStreamDatabase, SessionStreamStore, t3_hooks
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_streams.model import parse_timestamp, utc_now
from lu_machinery.session_streams.store import LeaseConflictError
from lu_machinery.session_streams.t3_code import MODE, ONLY_QUESTIONS, holder, timing
from lu_machinery.session_streams.t3_unit import STOP_SIGNALS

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


def refusal(line: bytes) -> bytes | None:
    """The answer to a request for permission, as Claude gave it to itself without T3 Code. None for all else."""
    if b"can_use_tool" not in line:
        return None
    message = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
    request = message.get("request")
    if message.get("type") != "control_request" or request.get("subtype") != "can_use_tool":
        return None
    if request["tool_name"] == "AskUserQuestion":
        return None
    no = {"behavior": "deny", "message": "Nobody is asked for permission in this seat, so this call was refused."}
    answer = {"subtype": "success", "request_id": message["request_id"], "response": no}
    return json.dumps({"type": "control_response", "response": answer}).encode() + b"\n"


def only_questions(command: list[str]) -> int:
    """Run Claude and pass each line on, both ways. Only a request for permission is answered here."""
    # No shell. The launcher wrote this command.
    claude = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    # The service gives these signals to every process of the seat. Claude ends first, as without this program.
    # Before Claude is there, a stop ends this program, so it cannot start a Claude that never heard of the stop.
    for number in STOP_SIGNALS:
        signal.signal(number, lambda *_: None)
    to_claude, from_claude = claude.stdin, claude.stdout
    if to_claude is None or from_claude is None:
        raise RuntimeError("no pipes to Claude")
    # One writer, so an answer never cuts a line of T3 Code, and reading Claude never waits for writing to it.
    lines: SimpleQueue[bytes | None] = SimpleQueue()
    showing = Event()

    def listen() -> None:
        for line in sys.stdin.buffer:
            lines.put(line)
        lines.put(None)

    def write() -> None:
        with contextlib.suppress(OSError), to_claude:  # a Claude that has ended reads no more
            for line in iter(lines.get, None):
                to_claude.write(line)
                to_claude.flush()

    def show() -> None:
        # If T3 Code is gone, Claude finds its output closed, as without this program.
        with from_claude:
            for line in from_claude:
                try:
                    answer = refusal(line)
                except Exception:
                    claude.terminate()  # an answer that nobody can give would hold the turn for ever
                    raise
                if answer:
                    lines.put(answer)
                else:
                    showing.set()
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                    showing.clear()

    threads = [Thread(target=work, daemon=True) for work in (listen, write, show)]
    for thread in threads:
        thread.start()
    status = claude.wait()
    # A command that Claude left behind can keep its output open. A line that T3 Code reads slowly is no such case.
    shown = threads[-1]
    shown.join(timing()["command_seconds"])
    while shown.is_alive() and showing.is_set():
        shown.join(timing()["command_seconds"])
    # An ordinary exit would wait for the thread that still listens to T3 Code.
    os._exit(status if status >= 0 else 128 - status)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [ONLY_QUESTIONS]:
        return only_questions(argv[1:])
    try:
        path, stream, folder, expected, mode = argv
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

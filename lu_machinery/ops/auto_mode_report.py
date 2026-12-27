"""One table that compares driver lanes by what their Claude transcripts recorded (#3456 AC-07).

Claude Code writes the outcome of every permission check into the session transcript
(``permissionDecision`` and ``toolDenialKind``, seen in 2.1.357). This reads those records;
it runs no service and changes nothing. See docs/runbooks/lane-auto-mode.md.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth, task_log_io
from lu_machinery.secret_redactor import redact_text

STILL_SECONDS = 600  # not-a-parameter: part of what the "Minutes still" column means
COLUMNS = (
    "Lane", "Sessions", "Judged", "Blocked", "Wrongly blocked", "No verdict",
    "Refused by our hooks", "Minutes still", "Work landed",
)
_MAX_DEPTH = 512  # not-a-parameter: every transcript reader's JSON bound


@dataclass
class LaneCounts:
    sessions: int = 0
    judged: int = 0
    blocked: int = 0
    no_verdict: int = 0
    hook_refused: int = 0
    still_seconds: float = 0
    blocks: list[str] = field(default_factory=list)


def _records(path: Path) -> Iterator[dict[str, Any]]:
    with io.TextIOWrapper(task_log_io.open_task_log(path), encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json_depth.loads(line, max_depth=_MAX_DEPTH)
            except (ValueError, RecursionError):
                continue  # a line still being written, or not a record
            if isinstance(record, dict):
                yield record


def _when(record: dict[str, Any]) -> dt.datetime | None:
    try:
        moment = dt.datetime.fromisoformat(str(record.get("timestamp")))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _content(record: dict[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [item for item in content if isinstance(item, dict)] if isinstance(content, list) else []


def _opening_prompt(path: Path) -> str:
    """The session's first prompt; later text or a tool result may quote another lane's."""
    for record in _records(path):
        if record.get("type") != "user" or record.get("isMeta") or record.get("isSidechain"):
            continue
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content
        if texts := [str(item.get("text")) for item in _content(record) if item.get("type") == "text"]:
            return "\n".join(texts)
    return ""


def lane_sessions(projects: Path, lane: str) -> list[Path]:
    """The lane's own session files: the launcher's prompt names the lease it claimed."""
    marker = f"The launcher already claimed the {lane} lease"
    return [path for path in sorted(task_log_io.transcript_paths(projects, "*/*.jsonl")) if marker in _opening_prompt(path)]


def count(sessions: list[Path], since: dt.datetime, until: dt.datetime) -> LaneCounts:
    total = LaneCounts()
    for session in sessions:
        seen = False
        # A session's subagents write their own files in a directory named after it.
        for path in [session, *sorted(session.with_suffix("").rglob("*.jsonl"))]:
            commands: dict[str, str] = {}
            previous: dt.datetime | None = None
            for record in _records(path):
                moment = _when(record)
                if moment is None:
                    continue
                if path == session:
                    if previous and (moment - previous).total_seconds() > STILL_SECONDS:
                        inside = min(moment, until) - max(previous, since)  # only the part within the days asked for
                        total.still_seconds += max(inside.total_seconds(), 0)
                    previous = moment
                if not since <= moment < until:
                    continue
                seen = True
                for item in _content(record):
                    if item.get("type") == "tool_use":
                        call = item.get("input")
                        text = call.get("command") if isinstance(call, dict) else None
                        commands[str(item.get("id"))] = f"{item.get('name')}: {text or json.dumps(call)}"
                decision = record.get("permissionDecision")
                if not isinstance(decision, dict):
                    continue
                kind = decision.get("reasonType")
                if kind == "hook" and decision.get("decision") == "reject":
                    total.hook_refused += 1
                if kind != "classifier":
                    continue
                total.judged += 1
                if decision.get("decision") != "reject":
                    continue
                if record.get("toolDenialKind") != "automode-blocked":
                    total.no_verdict += 1
                    continue
                total.blocked += 1
                for item in _content(record):
                    if item.get("type") != "tool_result":
                        continue
                    command = commands.get(str(item.get("tool_use_id")), "unknown call")
                    line = " ".join((redact_text(command) or "").split())[:160]
                    total.blocks.append(f"{moment:%m-%d %H:%M} [{decision.get('classifierCategory')}] {line}")
        total.sessions += seen
    return total


def render(rows: list[tuple[str, LaneCounts]], wrong: int | None, landed: list[str]) -> str:
    out = [f"| {' | '.join(COLUMNS)} |", f"| {' | '.join('---' for _ in COLUMNS)} |"]
    for index, (lane, row) in enumerate(rows):
        wrongly = "judge the list" if row.blocked and (index or wrong is None) else str(wrong if row.blocked else 0)
        work = landed[index] if index < len(landed) else "not given"
        out.append(
            f"| {lane} | {row.sessions} | {row.judged} | {row.blocked} | {wrongly} | {row.no_verdict} "
            f"| {row.hook_refused} | {row.still_seconds / 60:.0f} | {work} |"
        )
    for lane, row in rows:
        if row.blocks:
            out += ["", f"Blocked on {lane}:", *(f"- {text}" for text in row.blocks)]
            out += ["", "By rule: " + ", ".join(f"{name} {n}" for name, n in Counter(
                text.split("[", 1)[1].split("]", 1)[0] for text in row.blocks).most_common())]
    return "\n".join(out)


def _day(value: str) -> dt.datetime:
    return dt.datetime.combine(dt.date.fromisoformat(value), dt.time(), tzinfo=dt.UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.auto_mode_report",
        description="Compare driver lanes by the permission checks in their Claude transcripts.",
        epilog=(
            "Example:\n  .venv/bin/python -m lu_machinery.ops.auto_mode_report --projects \"$CLAUDE_CONFIG_DIR/projects\" \\\n"
            "    --lane kube-dojo --lane practice --since 2027-01-04 --until 2027-01-11 --landed 12 --landed 15\n\n"
            "Outputs: a Markdown table and the blocked commands on stdout; writes nothing.\n"
            "Exit codes: 0 table printed; 1 a lane has no session in the period; 2 usage error.\n"
            "Related: docs/runbooks/lane-auto-mode.md, issue #3456."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--projects", type=Path, required=True, help="Claude's projects directory of the lanes' account.")
    parser.add_argument("--lane", action="append", required=True, help="Lane name; the lane in auto mode first (repeatable).")
    parser.add_argument("--since", type=_day, required=True, help="First day, UTC, e.g. 2027-01-04.")
    parser.add_argument("--until", type=_day, required=True, help="Day after the last one, UTC, e.g. 2027-01-11.")
    parser.add_argument("--wrong", type=int, help="Blocked commands of the first lane judged wrong by hand.")
    parser.add_argument("--landed", action="append", default=[], help="Merged pull requests, one per --lane, in order.")
    args = parser.parse_args(argv)
    if not args.projects.is_dir():
        parser.error(f"--projects is not a directory: {args.projects}")
    rows = [(lane, count(lane_sessions(args.projects, lane), args.since, args.until)) for lane in args.lane]
    print(render(rows, args.wrong, args.landed))
    empty = [lane for lane, row in rows if not row.sessions]
    if empty:
        print(f"no session in the period: {', '.join(empty)}", file=sys.stderr)
    return 1 if empty else 0


if __name__ == "__main__":
    raise SystemExit(main())

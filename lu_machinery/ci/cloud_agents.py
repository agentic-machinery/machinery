"""Record a Claude cloud agent at its start, so that the Monitor can name it.

    python -m lu_machinery.ci.cloud_agents start --repository machinery --branch claude/cloud-queue \\
        --title "Repair the queue" --session session_01AbC --model claude-opus-5-6 \\
        --account a --task-id cloud-queue

A cloud agent runs on a machine of the provider, so no task record and no process here speaks for it. Its signs of
life are the commits and the pull request of its branch, which the Monitor reads anyway. The record says what those
cannot: the work in plain words, the model that writes it, the account it uses and its task name (the ``X-Agent``
line of its commits). It asks no cloud session and sends nothing. See docs/runbooks/cloud-test-runs.md.

Exit codes: 0 recorded, 2 refused.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.scratch import ensure_scratch_root, resolve_scratch_root
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

FOLDER = "cloud-agents"  # below the scratch root, beside the records of cloud_test_run
HOURS = 6  # not-a-parameter: how long a cloud agent is given unless its start says otherwise
_KEPT = timedelta(days=1)  # not-a-parameter: past its time limit a silent agent stays on the page this long
_JSON_DEPTH = 5  # not-a-parameter: a record is flat
_FIELDS = {
    "task_id": r"[a-z0-9][a-z0-9-]{0,63}", "branch": r"claude/[A-Za-z0-9][A-Za-z0-9._-]{0,99}",
    "session": r"session_\w{1,99}", "model": r"claude-[a-z0-9.-]{1,60}", "account": r"[a-z][a-z0-9-]{0,31}",
    "title": r"\S(?:.{0,198}\S)?", "repository": r"[a-z0-9][a-z0-9-]{0,63}",
}


def _checked(record: dict[str, Any]) -> dict[str, Any]:
    for name, pattern in _FIELDS.items():
        if not isinstance(record[name], str) or not re.fullmatch(pattern, record[name]):
            raise ValueError(f"{name} does not have the form {pattern}")
    return record


def start(record: dict[str, Any], *, now: datetime, hours: float) -> Path:
    """Write the record of one cloud agent. A second start with the same task name is refused."""
    if not hours > 0:
        raise ValueError("the time limit must be more than 0 hours")
    repo = load_fleet_repos().get(_checked(record)["repository"])
    if repo is None or repo.authorized_visibility != "public":
        raise ValueError("only a public repository of the registry goes to the cloud")
    folder = ensure_scratch_root() / FOLDER
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / f"{record['task_id']}.json"
    text = json.dumps({**record, "started_at": now.isoformat(), "until": (now + timedelta(hours=hours)).isoformat()})
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=folder, suffix=".tmp") as file:
        file.write(text)
        file.flush()
        os.link(file.name, target)  # the record is there whole or not at all, and never replaces another
    return target


def recorded(now: datetime) -> tuple[list[dict[str, Any]], int]:
    """The cloud agents whose time limit is not long over, and how many records cannot be read.

    ``started_at`` and ``until`` are times. Raises OSError when the folder cannot be read."""
    records: list[dict[str, Any]] = []
    unreadable = 0
    try:
        paths = [path for path in (resolve_scratch_root() / FOLDER).iterdir() if path.suffix == ".json"]
    except FileNotFoundError:
        return records, unreadable
    for path in paths:
        try:
            record = _checked(json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH))
            started, until = (datetime.fromisoformat(record[name]).astimezone(UTC) for name in ("started_at", "until"))
            if now < until + _KEPT:
                records.append({**record, "started_at": started, "until": until})
        except FileNotFoundError:  # the scratch cleanup was faster
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            unreadable += 1
    return sorted(records, key=lambda record: record["started_at"]), unreadable


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lu_machinery.ci.cloud_agents", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    command = parser.add_subparsers(dest="command", required=True).add_parser("start", help="record a cloud agent that was just started")
    command.add_argument("--repository", required=True, help="registry key of the public repository, e.g. machinery")
    command.add_argument("--branch", required=True, help="the branch it pushes, e.g. claude/cloud-queue")
    command.add_argument("--title", required=True, help="the work in plain words, which the Monitor may show")
    command.add_argument("--session", required=True, help="the ID that `claude --cloud` printed, e.g. session_01AbC")
    command.add_argument("--model", required=True, help="the full name of the model that writes")
    command.add_argument("--task-id", required=True, help="the name in the X-Agent line of its commits, e.g. cloud-queue")
    command.add_argument("--account", required=True, help="the Claude account whose allowance it uses")
    command.add_argument("--hours", type=float, default=HOURS, help="its time limit in hours (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        start({name: getattr(args, name) for name in _FIELDS}, now=datetime.now(UTC), hours=args.hours)
    except FileExistsError:
        print(f"refused: a cloud agent with the task name {args.task_id} is recorded already", file=sys.stderr)
        return 2
    except (OSError, ValueError, OverflowError, FleetRepoError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"recorded {args.task_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

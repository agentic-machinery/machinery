"""Report or compress quiet Claude worker transcripts in scheduled cleanup (#3198)."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from contextlib import ExitStack
from functools import partial
from pathlib import Path

from lu_machinery.common import json_depth, task_log_io
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher.environment import claude_config_dir
from lu_machinery.maintenance import claude_session_scratch as scratch
from lu_machinery.maintenance import task_log_retention as retention


def _worker_session(root: Path, record: dict, cutoff: float) -> tuple[str, float, float] | None:
    # Dispatch starts a fresh Claude -p session, never --resume. Require its own
    # native init event inside this run, not a UUID mentioned in prompt text.
    if (record.get("agent") != "claude" or "orchestrator" in record
            or record.get("mode") == "orchestrator"
            or (record.get("options") or {}).get("orchestrator_stream")):
        return None
    start = task_log_io.run_not_before(record)
    reason, end = retention._record_settlement(record, cutoff)
    if reason or not start or not end:
        return None
    log = root / "logs" / f"{record['task_id']}.stdout.log"
    with task_log_io.open_task_log(log, not_before=start, max_bytes=retention._MAX_RECORD_BYTES, allow_truncate=True) as stream:
        if stream.mtime_ns / 1e9 < start.timestamp():
            return None
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            try:
                event = json_depth.loads(raw, max_depth=json_depth.MAX_DEPTH_CEILING)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init":
                sid = event.get("session_id")
                if isinstance(sid, str) and scratch._SESSION_RE.fullmatch(sid):
                    return sid, start.timestamp(), end.timestamp()
                break
    return None


_MIN_AGE_DAYS_ENV = "LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS"
_DEFAULT_MIN_AGE_DAYS = 7  # not-a-parameter: AC-1 default when LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS is unset (#3198)
_MIN_AGE_DAYS_BOUNDS = (2, 30)  # not-a-parameter: AC-1 validation range for LU_SESSION_TRANSCRIPT_MIN_AGE_DAYS (#3198)


def _min_age_days() -> int:
    raw = os.environ.get(_MIN_AGE_DAYS_ENV)
    if raw is None:
        return _DEFAULT_MIN_AGE_DAYS
    if raw.isascii() and raw.isdigit() and not raw.startswith("0") and len(raw) <= 2:
        days = int(raw)
        if _MIN_AGE_DAYS_BOUNDS[0] <= days <= _MIN_AGE_DAYS_BOUNDS[1]:
            return days
    raise ValueError(
        f"{_MIN_AGE_DAYS_ENV} must be a whole number from {_MIN_AGE_DAYS_BOUNDS[0]} to {_MIN_AGE_DAYS_BOUNDS[1]}"
    )


def _same_run(directory: int, name: str, digest: str) -> bool:
    return retention._read_record(directory, name)[1] == digest


def sweep(*, apply: bool = False) -> dict:
    enabled = apply and os.environ.get("LU_SESSION_TRANSCRIPT_COMPRESS") == "1"
    try:
        min_age_days = _min_age_days()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return {
            "apply": enabled, "min_age_days": None, "GB": 0, "files": 0, "bytes": 0,
            "compressed": 0, "saved": 0, "withheld": 0, "errors": 1, "error": str(exc),
        }
    report = {
        "apply": enabled, "min_age_days": min_age_days, "GB": 0, "files": 0, "bytes": 0,
        "compressed": 0, "saved": 0, "withheld": 0, "errors": 0,
    }
    root = tasks_dir()
    cutoff = time.time() - min_age_days * 86400
    candidates: dict[tuple[str, str], Path | None] = {}
    for account in ("a", "b"):
        config = claude_config_dir(account)
        if not config:
            continue
        for candidate in (Path(config) / "projects").glob("*/*.jsonl"):
            if scratch._SESSION_RE.fullmatch(candidate.stem):
                key = account, candidate.stem
                candidates[key] = None if key in candidates else candidate
    if not candidates:
        return report
    live = scratch.process_evidence().live_sessions
    with ExitStack() as stack:
        tasks = scratch._open_path(root)
        stack.callback(os.close, tasks)
        archive = retention._open_child(tasks, retention.ARCHIVE_DIR_NAME, stack)
        for directory in (tasks, archive):
            if directory is None:
                continue
            for name in os.listdir(directory):
                if not name.endswith(".json") or not retention._task_id(name[:-5]):
                    continue
                try:
                    record, digest = retention._read_record(directory, name)
                    if not record or record.get("task_id") != name[:-5] or record.get("schema_version") != 2:
                        continue
                    session = _worker_session(root, record, cutoff)
                    if not session:
                        continue
                    sid, started, finished = session
                    path = candidates.get((record.get("claude_account") or "a", sid))
                    if not path or sid in live:
                        continue
                    with ExitStack() as locks:
                        if retention._lock_task(tasks, record["task_id"], apply=enabled, stack=locks):
                            continue
                        parent = scratch._open_path(path.parent)
                        locks.callback(os.close, parent)
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                                or not started <= info.st_mtime <= finished or info.st_nlink != 1):
                            continue
                        report["files"] += 1
                        report["bytes"] += info.st_size
                        if enabled:
                            outcome, raw, stored = task_log_io.compress_task_log_below(
                                parent, path.name, task_id=sid, min_bytes=0, expected_info=info, transcript=True,
                                verify_unchanged=partial(_same_run, directory, name, digest),
                            )
                            report["compressed"] += int(outcome == "compressed")
                            report["saved"] += raw - stored
                            report["withheld"] += int(outcome != "compressed")
                except (FileNotFoundError, task_log_io.StaleTaskLogError):
                    continue
                except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                    report["errors"] += 1
    return {**report, "GB": report["bytes"] / 1e9}


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(
        description="Estimate Claude transcript compression candidates.\nUse for planning. Only scheduled cleanup can apply.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples: .venv/bin/python -m {scratch._mod('maintenance', 'session_transcripts')}
Environment: {_MIN_AGE_DAYS_ENV} (default {_DEFAULT_MIN_AGE_DAYS}, whole numbers {_MIN_AGE_DAYS_BOUNDS[0]}-{_MIN_AGE_DAYS_BOUNDS[1]}).
Outputs: JSON counts, min_age_days, and decimal GB on stdout. No changes.
Exit codes: 0 complete, 1 config or inventory errors, 2 invalid arguments.
Related: docs/runbooks/tmp-retention.md (#3198)
""",
    ).parse_args(argv)
    summary = sweep()
    print(json.dumps(summary))
    return int(bool(summary["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())

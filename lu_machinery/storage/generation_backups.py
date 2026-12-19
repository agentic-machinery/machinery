"""Read back Sources bytes from completed Linux backup runs, without staging another database.

A publication receipt proves the local digest. Only a successful dump of the
database snapshot named by a COMPLETE receipt proves the backup.
An online SQLite backup can pass integrity_check and still have different bytes.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.storage.topology import is_generation_name

_DUMP_IDLE_SECONDS = 30.0
_DUMP_LIMIT_SECONDS = 3600.0
_SNAPSHOT = re.compile(r"[0-9a-f]{64}")


def _metadata(env: dict[str, str], *args: str) -> Any:
    try:
        result = subprocess.run(
            ["restic", *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=True,
        )
        return json_depth.loads(result.stdout, max_depth=512)
    except OSError, subprocess.SubprocessError, ValueError, RecursionError:
        return None


def _matches(env: dict[str, str], snapshot: str, path: str, size: int, digest: str) -> bool:
    # A buffered read can block even after the first byte arrives. Bound each
    # wait for progress and the entire stream, including exit after EOF.
    try:
        process = subprocess.Popen(
            ["restic", "dump", snapshot, path],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            assert process.stdout is not None
            deadline = time.monotonic() + _DUMP_LIMIT_SECONDS
            actual = hashlib.sha256()
            total = 0
            with process.stdout, selectors.PollSelector() as poll:
                poll.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = min(_DUMP_IDLE_SECONDS, deadline - time.monotonic())
                    if remaining <= 0 or not poll.select(remaining):
                        return False
                    chunk = os.read(process.stdout.fileno(), min(1 << 20, size + 1 - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > size:
                        return False
                    actual.update(chunk)
            if total != size or actual.hexdigest() != digest:
                return False
            remaining = min(_DUMP_IDLE_SECONDS, deadline - time.monotonic())
            return remaining > 0 and process.wait(timeout=remaining) == 0
        finally:
            # No Popen context manager: its unconditional wait can retain the
            # writer lock on early rejection. Stop the private dump group too.
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
    except OSError, subprocess.SubprocessError:
        return False


@dataclass(frozen=True)
class _Backup:
    run: str
    receipt: str
    database: str
    path: str
    size: int
    digest: str


def _completed(env: dict[str, str], directory: Path) -> Iterator[_Backup]:
    """Read only complete runs. Bind each database to its receipt, run tag and snapshot."""
    snapshots = _metadata(env, "snapshots", "--json", "--tag", "receipt,complete", "--tag", "db")
    if not isinstance(snapshots, list):
        return
    parts: dict[str, list[str]] = {}
    completed: list[tuple[str, str]] = []
    for item in snapshots:
        if not isinstance(item, dict):
            continue
        sid, tags = item.get("id"), item.get("tags")
        if not isinstance(sid, str) or not _SNAPSHOT.fullmatch(sid) or not isinstance(tags, list):
            continue
        if not all(isinstance(tag, str) for tag in tags):
            continue
        parts[sid] = tags
        if "receipt" in tags and "complete" in tags:
            completed.append((str(item.get("time", "")), sid))
    # Stable choice across dry run and apply when several runs back up the same selection.
    for _, manifest in sorted(completed, reverse=True):
        receipt = _metadata(env, "dump", manifest, "/lu-offsite/RECEIPT.json")
        if not isinstance(receipt, dict) or receipt.get("status") != "COMPLETE":
            continue
        run = receipt.get("run")
        if not isinstance(run, str) or not run or f"run-{run}" not in parts[manifest]:
            continue
        databases, ids = receipt.get("databases"), receipt.get("db_snapshots")
        if not isinstance(databases, dict) or not isinstance(ids, list):
            continue
        for path, entry in databases.items():
            name = Path(path).name
            if not is_generation_name(name) or path != str(directory / name):
                continue
            if not isinstance(entry, dict) or entry.get("status") != "covered" or entry.get("integrity") != "ok":
                continue
            database, size, digest = entry.get("snapshot"), entry.get("bytes"), entry.get("sha256")
            if (
                not isinstance(database, str)
                or database not in ids
                or type(size) is not int
                or not isinstance(digest, str)
            ):
                continue
            db_tags = parts.get(database, [])
            if "db" in db_tags and f"run-{run}" in db_tags:
                yield _Backup(run, manifest, database, path, size, digest)


def _manifest_matches(env: dict[str, str], backup: _Backup) -> bool:
    manifest = _metadata(env, "dump", backup.database, "/lu-offsite/DATABASES.json")
    if not isinstance(manifest, dict) or manifest.get("run") != backup.run:
        return False
    databases = manifest.get("databases")
    entry = databases.get(backup.path) if isinstance(databases, dict) else None
    return (
        isinstance(entry, dict)
        and entry.get("integrity") == "ok"
        and type(entry.get("bytes")) is int
        and entry["bytes"] == backup.size
        and entry.get("sha256") == backup.digest
    )


class GenerationBackups:
    """One lazy receipt scan per plan. Apply always starts a fresh scan under the writer lock."""

    def __init__(self, directory: Path) -> None:
        self._env = os.environ.copy()
        self._pending = _completed(self._env, directory) if self._env.get("RESTIC_REPOSITORY") else iter(())
        self._seen: dict[str, list[_Backup]] = {}

    def _candidates(self, path: str) -> Iterator[_Backup]:
        yield from self._seen.get(path, [])
        for backup in self._pending:
            self._seen.setdefault(backup.path, []).append(backup)
            if backup.path == path:
                yield backup

    def verify(self, generation: Path, size: int, digest: str) -> dict[str, str] | None:
        for copy in self._candidates(str(generation)):
            if copy.size != size or copy.digest != digest or not _manifest_matches(self._env, copy):
                continue
            if _matches(self._env, copy.database, copy.path, size, digest):
                return {"receipt_snapshot": copy.receipt, "database_snapshot": copy.database}
        return None

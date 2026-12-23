"""What both ends of the placement protocol share: a run's names and digests, and its durable JSON files.

``hands_serve`` answers a check of every placed worker every few seconds, each in a new process, so this module
imports only the standard library and ``json_depth``. ``placement`` re-exports these names for main's side (#3233).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth

MAIN = "main"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_NONCE = re.compile(r"[a-f0-9]{8,64}")
_BLOB = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_HOOK = re.compile(r"(?!post-)[a-z][a-z-]{0,31}")
_JSON_MAX_DEPTH = 64  # not-a-parameter: a parser bound far deeper than any document the protocol writes
PLACED_MODES = ("read-only", "workspace-write")
# What a server reports about its test-slot pool to the Monitor (#3227). Placement does not read it.
SLOT_COUNTS = ("pool_size", "slots_in_use", "queue_depth")


def is_push_gate(value: object) -> bool:
    """A repository's required push gate: Git hook name -> SHA-256 of its file (#2883).

    No ``post-`` hook: it runs too late to stop anything, and the dispatcher wraps those in its own worktrees."""
    return isinstance(value, dict) and all(
        _HOOK.fullmatch(hook) and isinstance(digest, str) and _SHA256.fullmatch(digest) for hook, digest in value.items())


class PlacementError(ValueError):
    """A typed placement refusal or failure; ``code`` is the record's error text."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_durable(directory: Path, root: Path) -> None:
    """Make every level of ``directory`` below the durable ``root`` exist and survive a crash.

    Each level's parent is synced whether this call created it or found it: another writer may have created a
    shared directory and not yet synced its parent, and its name alone proves nothing after a power loss.
    """
    _check_within(directory, root)
    cursor = root
    levels = directory.relative_to(root).parts
    for part in levels:
        cursor = cursor / part
        try:
            cursor.mkdir(mode=0o700)
        except FileExistsError:
            if not cursor.is_dir():
                raise
        _fsync_dir(cursor.parent)


def _write_json(path: Path, doc: Mapping[str, object], *, root: Path, exclusive: bool = False) -> None:
    """Write beside the target, fsync the file, rename (or link when exclusive), then fsync the directory."""
    _mkdir_durable(path.parent, root)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(staged, "x", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
            stream.write(json.dumps(doc, sort_keys=True, allow_nan=False))
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            os.link(staged, path)
        else:
            os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _read_json(path: Path) -> dict[str, Any]:
    doc = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    if not isinstance(doc, dict):
        raise PlacementError("placement_record_invalid", str(path))
    return doc


def _unlink_durable(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_dir(path.parent)


def _check_within(directory: Path, root: Path) -> None:
    """Main writes only below a root whose durability it owns; the test is lexical, so ``..`` is refused."""
    if not directory.is_relative_to(root) or ".." in directory.relative_to(root).parts:
        raise PlacementError("placement_path_invalid", f"{directory} is outside {root}")


def run_hash(task_id: str, nonce: str) -> str:
    """``<h>``: names every remote object of one run (units, run dir, fence)."""
    return hashlib.sha256(task_id.encode() + b"\x00" + nonce.encode()).hexdigest()[:24]


def unit_name(h: str, n: int) -> str:
    return f"lu-hand-r{h}-{n}"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def inputs_digest(blobs: Mapping[str, bytes]) -> str:
    return input_manifest_digest({name: _sha256(data) for name, data in blobs.items()})


def input_manifest_digest(hashes: Mapping[str, str]) -> str:
    """The launch identity's canonical digest over blob names and SHA-256 values."""
    return _sha256(json.dumps(dict(hashes), sort_keys=True, separators=(",", ":")).encode())


def launch_digest(task_id: str, nonce: str, server: str, n: int, inputs_sha256: str) -> str:
    """Binds one launch to its run, server, number and inputs; the gate and the seal must repeat it."""
    text = json.dumps({"task_id": task_id, "nonce": nonce, "server": server, "n": n, "inputs": inputs_sha256},
                      sort_keys=True)
    return _sha256(text.encode())

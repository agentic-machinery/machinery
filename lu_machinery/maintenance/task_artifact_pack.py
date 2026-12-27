"""Publish immutable task ZIPs under the retention family lock."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.task_log_io import entry_identity
from lu_machinery.common.task_scratch import fd_mount_id
from lu_machinery.fleet.regenerable_output import artifact_tree_fingerprint
from lu_machinery.orchestration.execution_safe_git import run_git
from lu_machinery.orchestration.worktree_artifacts import _open_parent


def _check(ok):
    if not ok:
        raise ValueError("artifact proof failed")


class Published:
    """Index published blobs by size once, including copies under other names."""

    def __init__(self, roots):
        self.roots = roots
        self.blobs = None
        self.verified = {}

    def lookup(self, size, digest):
        if self.blobs is None:
            blobs = {}
            for key, repo in self.roots.repos:
                if not (ref := self.roots.published_ref(repo)):
                    continue
                head = self.roots._git(repo, ["rev-parse", "--verify", ref])
                head.check_returncode()
                commit = head.stdout.decode().strip()
                tree = self.roots._git(repo, ["ls-tree", "-rlz", commit])
                tree.check_returncode()
                for line in tree.stdout.split(b"\0")[:-1]:
                    meta, path = line.split(b"\t", 1)
                    mode, _, oid, length = meta.split()
                    if mode in (b"100644", b"100755"):
                        blobs.setdefault(int(length), {})[oid] = (repo, key, commit, os.fsdecode(path))
            self.blobs = blobs
        candidates = self.blobs.get(size, {})
        while digest not in self.verified and candidates:
            oid, (repo, key, commit, path) = candidates.popitem()
            with tempfile.TemporaryFile() as blob:
                run_git(["cat-file", "blob", oid.decode("ascii")], cwd=repo, stdout=blob, stderr=subprocess.PIPE, check=True)
                blob.seek(0)
                self.verified[hashlib.file_digest(blob, "sha256").hexdigest()] = [key, commit, path]
        return self.verified.get(digest)


def _source(root, path, mount):
    parent, owned = _open_parent(root, Path(path).parts[:-1])
    try:
        stream = os.fdopen(safe_open_below(parent, Path(path).name, os.O_RDONLY), "rb")
    finally:
        if owned:
            os.close(parent)
    if fd_mount_id(stream.fileno()) != mount:
        stream.close()
        raise ValueError("mount changed")
    return stream


def _inventory(root, snapshot, mount, published):
    rows, seen, links = {}, {}, Counter()
    blocks = os.fstat(root).st_blocks
    for path, (_, inode, mode, size, _, _, nlink) in snapshot:
        _check(not re.search(r"(^|/)(context-handoff-|adopted-by-|[^/]+-[a-f0-9]{64}\.json$)", path))
        if stat.S_ISDIR(mode):
            parent, _ = _open_parent(root, Path(path).parts)
            try:
                blocks += os.fstat(parent).st_blocks
            finally:
                os.close(parent)
            rows[path] = {"directory": True}
            continue
        links[inode] += 1
        if inode not in seen:
            with _source(root, path, mount) as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
                seen[inode] = (path, os.fstat(source.fileno()).st_blocks)
            ref = published.lookup(size, digest)
            rows[path] = {"size": size, "sha256": digest, **({"git": ref} if ref else {"member": "files/" + path})}
        else:
            rows[path] = rows[seen[inode][0]]
        if links[inode] == nlink:
            blocks += seen[inode][1]
    return rows, blocks * 512


def _stage(stack, parent, apply):
    if not apply:
        return stack.enter_context(tempfile.TemporaryFile())
    return stack.enter_context(os.fdopen(os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=parent), "w+b"))


def _publish(parent, name, stream):
    stream.flush()
    os.fsync(stream.fileno())
    os.link(f"/proc/self/fd/{stream.fileno()}", name, dst_dir_fd=parent)
    os.fsync(parent)


def _existing(stack, parent, name):
    try:
        return stack.enter_context(os.fdopen(safe_open_below(parent, name, os.O_RDONLY), "rb"))
    except FileNotFoundError:
        return None


def pack(parent, name, root, published, *, apply):
    """Retry a partial unlink only against the original complete, verified ZIP."""
    mount = fd_mount_id(parent)
    _check(mount is not None and fd_mount_id(root) == mount)
    snapshot = artifact_tree_fingerprint(root, device=os.fstat(parent).st_dev, mount_id=mount)
    rows, freed = _inventory(root, snapshot, mount, published)
    with ExitStack() as stack:
        archive = _existing(stack, parent, name + ".zip")
        index = _existing(stack, parent, name + ".index")
        fresh = archive is None
        if fresh:
            _check(index is None)
            archive = _stage(stack, parent, apply)
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
                for path, row in rows.items():
                    if row.get("member") == "files/" + path:
                        with _source(root, path, mount) as source, out.open(row["member"], "w", force_zip64=True) as dest:
                            shutil.copyfileobj(source, dest, 1024 * 1024)
                manifest = json.dumps(rows, indent=2).encode()
                _check(len(manifest) <= 32 * 1024 * 1024)
                out.writestr("index.json", manifest)
            archive.flush()
            if apply:
                _publish(parent, name + ".zip", archive)
                archive = _existing(stack, parent, name + ".zip")
            freed -= os.fstat(archive.fileno()).st_blocks * 512
        identities = {".zip": entry_identity(os.fstat(archive.fileno()))}
        with zipfile.ZipFile(archive) as check:
            _check(check.getinfo("index.json").file_size <= 32 * 1024 * 1024)
            data = check.read("index.json")
            stored = json_depth.loads(data, max_depth=4)
            _check(isinstance(stored, dict) and (not fresh or rows == stored))
            for path, row in rows.items():
                previous = stored[path]
                _check(isinstance(previous, dict))
                _check(previous == row or ("member" in row and "member" in previous
                       and previous["sha256"] == row["sha256"] and previous["size"] == row["size"]))
            checked = {}
            for row in stored.values():
                _check(isinstance(row, dict))
                if "member" not in row:
                    continue
                member = row["member"]
                if member in checked:
                    _check(checked[member] == row)
                    continue
                checked[member] = row
                with check.open(member) as stream:
                    _check(hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"] and stream.tell() == row["size"])
        if index is None:
            index = _stage(stack, parent, apply)
            index.write(data)
            index.flush()
            if apply:
                _publish(parent, name + ".index", index)
                index = _existing(stack, parent, name + ".index")
            else:
                index.seek(0)
            freed -= os.fstat(index.fileno()).st_blocks * 512
        identities[".index"] = entry_identity(os.fstat(index.fileno()))
        _check(index.read(len(data) + 1) == data)
        if apply:
            os.fsync(parent)
        return snapshot, freed, identities

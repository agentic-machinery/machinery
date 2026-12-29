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

MEDIA = {
    **dict.fromkeys([".png", ".jpeg", ".jpg", ".gif", ".webp", ".avif", ".heic", ".tif", ".tiff", ".bmp", ".svg"], "image"),
    **dict.fromkeys([".mp3", ".ogg", ".oga", ".opus", ".wav", ".flac", ".m4a", ".aac", ".webm"], "audio"),
    ".pdf": "pdf",
}


class KeepLoose(Exception):
    """The original task folder is still required by a reader or a low-saving member."""

    def __init__(self, reason, media=None):
        super().__init__(reason)
        self.media = media or {}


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
            self.verified[_git_digest(repo, oid.decode("ascii"))] = [key, commit, path]
        return self.verified.get(digest)

    def verify(self, row):
        key, commit, path = row["git"]
        repo = dict(self.roots.repos)[key]
        _check(re.fullmatch(r"[a-f0-9]{40,64}", commit) and self.roots.published_ref(repo))
        self.roots._git(repo, ["merge-base", "--is-ancestor", commit, self.roots.published_ref(repo)]).check_returncode()
        _check(_git_digest(repo, f"{commit}:{path}") == row["sha256"])


def _git_digest(repo, oid):
    with tempfile.TemporaryFile() as blob:
        run_git(["cat-file", "blob", oid], cwd=repo, stdout=blob, stderr=subprocess.PIPE, check=True)
        blob.seek(0)
        return hashlib.file_digest(blob, "sha256").hexdigest()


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
            ref = published and published.lookup(size, digest)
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


def pack(parent, name, root, published, *, apply, index_bytes, packet_digests=frozenset()):
    """Retry a partial unlink only against the original complete, verified ZIP."""
    mount = fd_mount_id(parent)
    _check(mount is not None and fd_mount_id(root) == mount)
    snapshot = artifact_tree_fingerprint(root, device=os.fstat(parent).st_dev, mount_id=mount)
    with ExitStack() as stack:
        archive = _existing(stack, parent, name + ".zip")
        index = _existing(stack, parent, name + ".index")
        fresh = archive is None
        rows, freed = _inventory(root, snapshot, mount, published if fresh else None)
        for path, row in rows.items():
            if "/" not in path and "sha256" in row:
                if path.endswith(".tar.gz"):
                    raise KeepLoose("evidence_archive")
                if row["sha256"] in packet_digests:
                    raise KeepLoose("page_packet")
        if fresh:
            _check(index is None)
            archive = _stage(stack, parent, apply)
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
                for path, row in rows.items():
                    if row.get("member") == "files/" + path:
                        with _source(root, path, mount) as source, out.open(row["member"], "w", force_zip64=True) as dest:
                            shutil.copyfileobj(source, dest, 1024 * 1024)
                manifest = json.dumps(rows, indent=2).encode()
                _check(len(manifest) <= index_bytes)
                out.writestr("index.json", manifest)
            archive.flush()
            freed -= os.fstat(archive.fileno()).st_blocks * 512
        identities = {".zip": entry_identity(os.fstat(archive.fileno()))}
        with zipfile.ZipFile(archive) as check:
            _check(check.getinfo("index.json").file_size <= index_bytes)
            data = check.read("index.json")
            stored = json_depth.loads(data, max_depth=3)  # not-a-parameter: path map, metadata object, Git triple
            _check(isinstance(stored, dict) and (not fresh or rows == stored))
            low_savings = Counter()
            counted = set()
            for path, row in rows.items():
                previous = stored[path]
                _check(isinstance(previous, dict))
                _check(previous == row or (previous["sha256"], previous["size"]) == (row["sha256"], row["size"]))
                # Git-backed files need no member. One poorly compressed media file
                # keeps the whole folder, including its hard links, in place.
                member = previous.get("member")
                if (member and member not in counted and (kind := MEDIA.get(Path(path).suffix.lower()))
                        and check.getinfo(member).compress_size * 10 > row["size"] * 9):
                    low_savings[kind] += row["size"]
                    counted.add(member)
            if low_savings:
                raise KeepLoose("media_low_savings", low_savings)
            checked = {}
            for row in stored.values():
                _check(isinstance(row, dict))
                if row == {"directory": True}:
                    continue
                if "git" in row:
                    if not fresh:
                        published.verify(row)
                    continue
                member = row["member"]
                if member in checked:
                    _check(checked[member] == row)
                    continue
                checked[member] = row
                with check.open(member) as stream:
                    _check(hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"] and stream.tell() == row["size"])
        if fresh and apply:
            _publish(parent, name + ".zip", archive)
            identities[".zip"] = entry_identity(os.fstat(archive.fileno()))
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

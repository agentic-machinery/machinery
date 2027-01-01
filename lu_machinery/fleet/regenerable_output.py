"""Regenerable cache/build patterns and scratch preservation (#9828, #10061)."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import re
import stat
import subprocess
import tomllib
from collections.abc import Mapping
from compression import zstd
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from packaging.requirements import Requirement

from lu_machinery.common import json_depth
from lu_machinery.common.nofollow_walk import ComponentOpenError
from lu_machinery.orchestration.fleet_repos import learn_ukrainian_slug
from lu_machinery.orchestration.worktree_artifacts import REGENERABLE_CACHE_DIRECTORIES

DEPENDENCY_DIRECTORY = "node_modules"  # npm ci recreates dependencies from the tracked sibling package-lock.json.

# #10061: only ignored build-written files, never whole public/src/data trees.
# Commands below run from site/, except the explicitly repository-root commands.
SITE_BUILD_OUTPUT_PATTERNS = (
    # npm run build / build:shell / build:full: Astro emits every route tree.
    r"site/dist/.+",
    # Manifest and practice shards can contain unpublished work: hydration
    # refuses to clobber richer local data (#4917). Preserve them and .tmp files.
    # npm run hydrate:teacher: only these two SERVED_FILES are written.
    r"site/public/lexicon/practice-(?:deck|cloze)\.teacher\.json",
    # npm run hydrate: hydrate-lexicon-api-shards.ts calls copyPracticeApiShards.
    r"site/public/api/lexicon/practice-(?:index|lexemes|cloze)\.(?:A1|A2|B1|B2|C1)\.json",
    # Same command calls writeSearchShardFiles, writing direct JSON children.
    r"site/public/lexicon/search/[^/]+\.json",
    # Repository root: make atlas-export-runtime (scripts.atlas.export_runtime_shards).
    # Include interrupted _ExportStage writes as well as installed versions.
    r"site/public/atlas/(?:current|\.current-[0-9]+-[0-9a-f]+)\.json",
    r"site/public/atlas/versions/[^/]+/manifest\.json",
    r"site/public/atlas/versions/[^/]+/entries/[^/]+\.json\.gz",
    r"site/public/atlas/versions/[^/]+/search/(?:articles|aliases)/[^/]+\.json\.gz",
    r"site/public/atlas/versions/[^/]+/decks/(?:A1|A2|B1|B2|C1)/(?:index|lexemes|cloze)\.json\.gz",
    # npm run build*: astro.config.mjs pronunciation-fallback-manifest hook.
    r"site/public/audio/pronunciation/manifest\.json",
)
_SITE_BUILD_OUTPUT = re.compile("(?:" + "|".join(SITE_BUILD_OUTPUT_PATTERNS) + ")")

# These names alone never authorize deletion. The committed hydrators reproduce
# exactly the bytes pinned by their committed release pointers; richer local
# manifests/shards must still be preserved (#4917).
RELEASE_OUTPUT_PATTERNS = (
    r"site/src/data/lexicon-manifest\.json",
    r"site/public/lexicon/practice-(?:index|lexemes|cloze|stress|classify|paradigm|synonym|heritage|paronym|antonym|homonym|imperative)\.(?:A1|A2|B1|B2|C1)\.json",
)
_RELEASE_OUTPUT = re.compile("(?:" + "|".join(RELEASE_OUTPUT_PATTERNS) + ")")


def _release_is_recoverable(worktree: Path, stem: str, pointer: dict[str, Any]) -> bool:
    """Prefer a kept gzip; otherwise require fresh uploaded-asset metadata.

    The fixed sibling gzip is never regenerable/disposable: the ordinary
    preservation gate must retain it (or refuse removal at its unchanged cap).
    A gzip in this checkout therefore cannot prove its own deletion safe.
    """
    from lu_machinery.common import github_client
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    size, digest = pointer.get("gz_bytes"), pointer.get("gz_sha256")
    if type(size) is not int or size <= 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    kept = Path(f"site/src/data/{stem}.json.gz")
    if os.path.lexists(worktree / kept):
        if kept.as_posix() not in artifacts._git_paths(worktree, "--others", "--ignored", "--exclude-standard"):
            return False
        return _matches_release_pin(worktree, kept, (size, digest))
    tag, url = pointer.get("release_tag"), pointer.get("asset_url")
    if not isinstance(tag, str) or not tag:
        return False
    repository = learn_ukrainian_slug()
    prefix = f"https://github.com/{repository}/releases/download/"
    if not isinstance(url, str) or not url.startswith(f"{prefix}{quote(tag, safe='')}/"):
        return False
    result = github_client.run(
        ["gh", "api", f"repos/{repository}/releases/tags/{quote(tag, safe='')}"],
        cwd=worktree,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        fresh=True,
    )
    listing = json_depth.loads(result.stdout, max_depth=512)
    assets = listing.get("assets") if isinstance(listing, dict) else None
    if not isinstance(assets, list):
        return False
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("browser_download_url") == url]
    return len(matches) == 1 and (
        matches[0].get("state") == "uploaded"
        and type(matches[0].get("size")) is int
        and matches[0]["size"] == size
        and matches[0].get("digest") == f"sha256:{digest}"
    )


def committed_release_pins(worktree: Path, tracked: set[str]) -> dict[str, tuple[int, str]]:
    """Read clean HEAD pointers with recoverability proof once per inventory."""
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    pins = {}
    for stem, command in (
        ("lexicon-manifest", "hydrate-manifest.mjs"),
        ("lexicon-practice-deck", "hydrate-practice-deck.mjs"),
    ):
        pointer = f"site/src/data/{stem}.pointer.json"
        generator = f"site/scripts/{command}"
        if not {pointer, generator} <= tracked:
            continue
        try:
            # Check the index and worktree independently: a staged pointer
            # restored only on disk must not acquire committed provenance.
            for args in (
                ["diff", "--cached", "--quiet", "HEAD", "--", pointer, generator],
                ["diff", "--quiet", "--", pointer, generator],
            ):
                artifacts.safe_git(
                    args, cwd=worktree, env=artifacts._safe_git_env(), capture_output=True, check=True, timeout=30
                )
            committed = artifacts.safe_git(
                ["cat-file", "blob", f"HEAD:{pointer}"],
                cwd=worktree,
                env=artifacts._safe_git_env(),
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
            walked = artifacts._read_preserved_bytes(worktree / pointer, root=worktree)
            if walked.file_type != "regular" or walked.payload != committed:
                continue
            command_bytes = artifacts.safe_git(
                ["cat-file", "blob", f"HEAD:{generator}"],
                cwd=worktree,
                env=artifacts._safe_git_env(),
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
            command_file = artifacts._read_preserved_bytes(worktree / generator, root=worktree)
            if command_file.file_type != "regular" or command_file.payload != command_bytes:
                continue
            pointer_data = json_depth.loads(committed, max_depth=512)
            if not isinstance(pointer_data, dict):
                continue
            if not str(pointer_data.get("asset_url", "")).startswith(
                f"https://github.com/{learn_ukrainian_slug()}/releases/download/"
            ):
                continue
            if not all(pointer_data.get(key) for key in ("release_tag", "gz_sha256", "gz_bytes")):
                continue
            if not _release_is_recoverable(worktree, stem, pointer_data):
                continue
            if stem == "lexicon-manifest":
                if not all(
                    pointer_data.get(key)
                    for key in (
                        "manifest_version",
                        "manifest_fingerprint",
                        "fingerprint_schema_version",
                    )
                ):
                    continue
                entries = [
                    (
                        "site/src/data/lexicon-manifest.json",
                        pointer_data.get("json_bytes"),
                        pointer_data.get("json_sha256"),
                    )
                ]
            else:
                files = pointer_data.get("files")
                if (
                    pointer_data.get("package_schema_version") != 1
                    or not isinstance(files, list)
                    or len(files) != pointer_data.get("file_count")
                    or not all(pointer_data.get(key) for key in ("deck_version", "package_sha256", "package_bytes"))
                ):
                    continue
                entries = [
                    (f"site/public/lexicon/{item.get('path', '')}", item.get("bytes"), item.get("sha256"))
                    for item in files
                    if isinstance(item, dict)
                ]
                if len(entries) != len(files) or len({name for name, _, _ in entries}) != len(entries):
                    continue
            for name, size, digest in entries:
                if (
                    _RELEASE_OUTPUT.fullmatch(name)
                    and type(size) is int
                    and size >= 0
                    and isinstance(digest, str)
                    and re.fullmatch(r"[0-9a-f]{64}", digest)
                ):
                    pins[name] = (size, digest)
        except (OSError, ValueError, ComponentOpenError, subprocess.SubprocessError):
            # Unverifiable regeneration is ordinary task output, never permission.
            continue
    return pins


def _matches_release_pin(worktree: Path, relative: Path, pin: tuple[int, str]) -> bool:
    """Stream bytes through the existing descriptor walk; never follow a link."""
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    root_fd = artifacts._open_trusted_root(worktree)
    try:
        parent_fd, owned = artifacts._open_parent(root_fd, relative.parts[:-1])
        try:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            try:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or before.st_size != pin[0]:
                    return False
                digest = hashlib.sha256()
                size = 0
                while chunk := os.read(fd, 1024 * 1024):
                    size += len(chunk)
                    if size > pin[0]:
                        return False
                    digest.update(chunk)
                after = os.fstat(fd)
                # Rewalk after hashing: a renamed ancestor or replaced leaf
                # must not lend the old inode's proof to new local output.
                current_parent, current_owned = artifacts._open_parent(root_fd, relative.parts[:-1])
                try:
                    current = os.stat(relative.name, dir_fd=current_parent, follow_symlinks=False)
                finally:
                    if current_owned:
                        os.close(current_parent)
                return (size, digest.hexdigest()) == pin and (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_ctime_ns,
                ) == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                    current.st_ctime_ns,
                )
            finally:
                os.close(fd)
        finally:
            if owned:
                os.close(parent_fd)
    except (OSError, ValueError, ComponentOpenError):
        return False
    finally:
        os.close(root_fd)


# #10519: the issue-stream audit's refresh_sidecar_paths() returns runtime
# sidecars in orchestration/issue_stream_audit.py. These are shared runtime
# state that the next audit run rewrites. Older audit runs wrote them into the
# invoking checkout; exactly these two root-level names are regenerable. The
# size bound keeps unrelated output that merely reuses a name from vanishing.
AUDIT_REFRESH_STATE_FILES = frozenset(
    {
        "batch_state/issue_stream_audit_refresh.json",
        "batch_state/issue_stream_audit_refresh.lock",
    }
)
AUDIT_REFRESH_STATE_MAX_BYTES = 4096
_DATABASE_SUFFIXES = frozenset(
    extension + sidecar
    for extension in (".db", ".sqlite", ".sqlite3", ".db3", ".duckdb", ".mdb")
    for sidecar in ("", "-wal", "-shm", "-journal")
)


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


@dataclass
class CopyProofRun:
    """Trusted caller roots and identity-bound comparisons, owned by one reap."""

    primary: Path
    tasks: Path
    records: dict[Path, list] = field(default_factory=dict)
    comparisons: dict[tuple, bool] = field(default_factory=dict)
    worktrees: tuple[Path, ...] | None = None
    used_archives: dict[Path, tuple[dict, list[dict]]] = field(default_factory=dict)
    primary_tracked: set[str] | None = None
    primary_ignored: dict[str, bool] = field(default_factory=dict)
    receipt_publication_attempted: bool = False

    def retain_receipts(self) -> None:
        """Publish earlier retrieval locators before the checkout can be removed."""
        from lu_machinery.dispatcher.store import compact_file_rows, read_file_rows
        from lu_machinery.orchestration import worktree_artifacts as artifacts
        from lu_machinery.orchestration.task_record_store import task_record_path

        for path, (original, receipts) in self.used_archives.items():
            with artifacts.task_state_lock(path):
                current = json_depth.loads(path.read_text(), max_depth=512)
                if (current.get("task_id"), current.get("run_nonce")) != (
                    original.get("task_id"), original.get("run_nonce")
                ):
                    raise ValueError("copy proof task attribution changed")
                metadata = current.get("preserved_artifacts") or {}
                hot_path = task_record_path(self.tasks, current["task_id"])
                dependencies = read_file_rows(hot_path, "external_copies", metadata.get("external_copies", []))
                for receipt in receipts:
                    locator = {key: receipt[key] for key in ("location", "manifest_path", "content_sha256") if key in receipt}
                    if locator not in dependencies and metadata.get("location") != locator.get("location"):
                        dependencies.append(locator)
                metadata["external_copies"] = (
                    compact_file_rows(hot_path, "external_copies", dependencies)
                    if current.get("schema_version") == 2
                    else dependencies
                )
                current["preserved_artifacts"] = metadata
                artifacts.reaper_lifecycle._atomic_write(path, current)


_COPY_PROOF_RUN: contextvars.ContextVar[CopyProofRun | None] = contextvars.ContextVar("copy_proof_run", default=None)


@contextlib.contextmanager
def copy_proof_run(*, primary: Path, tasks: Path, publish_receipts: bool = False):
    """Bind preservation's trusted root; never discover it from the target .git.

    Comparisons re-open and stat both leaves on every use. Only unchanged
    identities reuse byte proof, so repeated inventories do not rehash stores.
    Earlier archive locators are published before removal when reused as proof.
    Reapers also publish after a preservation refusal. Read-only inventories
    leave publication disabled.
    """
    run = CopyProofRun(primary.resolve(strict=True), tasks)
    token = _COPY_PROOF_RUN.set(run)
    try:
        yield run
    finally:
        try:
            if publish_receipts and not run.receipt_publication_attempted:
                run.receipt_publication_attempted = True
                run.retain_receipts()
        finally:
            _COPY_PROOF_RUN.reset(token)


@contextlib.contextmanager
def _copy_leaf(root: Path, relative: Path):
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    root_fd = artifacts._open_trusted_root(root)
    try:
        parent_fd, owned = artifacts._open_parent(root_fd, relative.parts[:-1])
        try:
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            try:
                yield fd
            finally:
                os.close(fd)
        finally:
            if owned:
                os.close(parent_fd)
    finally:
        os.close(root_fd)


def _external_copy_matches(worktree: Path, relative: Path) -> bool:
    """Compare only a regular primary copy outside every repository worktree."""
    from lu_machinery.dispatcher.store import read_file_rows
    from lu_machinery.fleet import ignored_task_output
    from lu_machinery.orchestration.task_record_store import task_record_path

    run = _COPY_PROOF_RUN.get()
    if run is None:
        return False
    primary = run.primary
    try:
        candidates = [(relative, None)]
        if not os.path.lexists(primary / relative):
            if worktree not in run.records:
                run.records[worktree] = ignored_task_output.matching_worktree_records(
                    worktree, run.tasks, repo_root=primary, publish_cache=False
                )
            for record_path, record in run.records[worktree]:
                receipt = record.get("preserved_artifacts") or {}
                if not isinstance(receipt, dict):
                    continue
                # Retention and its release bind the original retrieval receipt.
                # Let preservation reuse that complete copy and its audit fields.
                if record.get("keep_worktree") or receipt.get("retention_release"):
                    continue
                previous = receipt.get("external_copies", [])
                if isinstance(previous, dict):
                    hot_path = task_record_path(run.tasks, record["task_id"])
                    previous = read_file_rows(hot_path, "external_copies", previous)
                    receipt["external_copies"] = previous
                if not isinstance(previous, list):
                    continue
                for saved in [receipt, *previous]:
                    if not isinstance(saved, dict) or saved.get("mode") == "record_only" or not isinstance(saved.get("location"), str):
                        continue
                    location = Path(saved["location"])
                    if (location.is_absolute() or ".." in location.parts
                        or not location.is_relative_to("batch_state/preserved")):
                        continue
                    candidates.append((location / relative, (record_path, record, saved)))
        for candidate_relative, archive in candidates:
            if _compare_external_copy(run, worktree, relative, candidate_relative):
                if archive is not None:
                    record_path, record, saved = archive
                    _, receipts = run.used_archives.setdefault(record_path, (record, []))
                    if saved not in receipts:
                        receipts.append(saved)
                return True
        return False
    except (OSError, ValueError, TypeError, ComponentOpenError, subprocess.SubprocessError):
        return False


def _compare_external_copy(run: CopyProofRun, worktree: Path, relative: Path, candidate_relative: Path) -> bool:
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    primary = run.primary
    try:
        candidate = primary / candidate_relative
        resolved = candidate.resolve(strict=True)
        # Reject links before opening as well as at every descriptor component.
        if resolved != candidate or resolved.is_relative_to(primary / ".worktrees"):
            return False
        if resolved.is_relative_to(worktree.resolve()) or primary.is_relative_to(worktree.resolve()):
            return False
        if run.worktrees is None:
            listing = artifacts.safe_git(
                ["worktree", "list", "--porcelain", "-z"], cwd=primary,
                env=artifacts._safe_git_env(), capture_output=True, check=True, timeout=30,
            ).stdout
            run.worktrees = tuple(
                Path(os.fsdecode(item[9:])).resolve()
                for item in listing.split(b"\0") if item.startswith(b"worktree ")
                and Path(os.fsdecode(item[9:])).resolve() != primary
            )
        if any(resolved.is_relative_to(tree) for tree in run.worktrees):
            return False
        if not candidate_relative.is_relative_to("batch_state/preserved"):
            if run.primary_tracked is None:
                run.primary_tracked = set(artifacts._git_paths(primary, "--cached"))
            name = candidate_relative.as_posix()
            if name not in run.primary_tracked:
                if name not in run.primary_ignored:
                    run.primary_ignored[name] = name in artifacts._git_paths(
                        primary, "--others", "--ignored", "--exclude-standard", "--", name
                    )
                if not run.primary_ignored[name]:
                    return False
        with _copy_leaf(worktree, relative) as source, _copy_leaf(primary, candidate_relative) as external:
            before = (os.fstat(source), os.fstat(external))
            if not all(stat.S_ISREG(info.st_mode) for info in before) or before[0].st_size != before[1].st_size:
                return False
            key = (worktree, relative, candidate_relative, *(_file_identity(info) for info in before))
            equal = run.comparisons.get(key)
            if equal is None:
                size = 0
                source_hash, external_hash = hashlib.sha256(), hashlib.sha256()
                while True:
                    left, right = os.read(source, 1024 * 1024), os.read(external, 1024 * 1024)
                    if left != right:
                        equal = False
                        break
                    if not left:
                        equal = size == before[0].st_size and source_hash.digest() == external_hash.digest()
                        break
                    size += len(left)
                    if size > before[0].st_size:
                        equal = False
                        break
                    source_hash.update(left)
                    external_hash.update(right)
            # Reopen paths to reject renamed ancestors or replaced leaves.
            with _copy_leaf(worktree, relative) as current_source, _copy_leaf(primary, candidate_relative) as current_external:
                if tuple(map(_file_identity, before)) != tuple(
                    _file_identity(os.fstat(fd)) for fd in (source, external)
                ) or tuple(map(_file_identity, before)) != tuple(
                    _file_identity(os.fstat(fd)) for fd in (current_source, current_external)
                ):
                    return False
            run.comparisons[key] = equal
            return equal
    except (OSError, ValueError, TypeError, ComponentOpenError, subprocess.SubprocessError):
        return False


def _parse_dependency_input(filename: str, payload: bytes) -> None:
    """Parse dependency inputs using their format's parser; invalid input raises ValueError."""
    text = payload.decode("utf-8")
    if filename == "package-lock.json":
        if not isinstance(json_depth.loads(text, max_depth=512), dict):
            raise ValueError("package lock must be a JSON object")
    elif filename in {"uv.lock", "poetry.lock"}:
        tomllib.loads(text)
    else:
        # Only public PEP 508 parsing proves these inputs. Unsupported pip
        # constructs remain gated rather than borrowing an existence proof.
        for line in text.splitlines():
            requirement = line.strip()
            if requirement and not requirement.startswith("#"):
                Requirement(requirement)


def _venv_is_rebuildable(worktree: Path, prefix: Path, tracked: set[str]) -> bool:
    """Require local venv metadata and an unchanged committed dependency input.

    Every classified leaf is separately walked without following links. Hard
    links, nested repositories and links out of the environment cannot borrow
    this proof. An arbitrary cache does not acquire the environment exemption.
    """
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    try:
        cfg = artifacts._read_preserved_bytes(worktree / prefix / "pyvenv.cfg", root=worktree)
        if cfg.file_type != "regular" or not re.search(rb"(?m)^home\s*=\s*\S+", cfg.payload):
            return False
        for filename in ("uv.lock", "poetry.lock", "requirements.txt", "requirements.lock"):
            lock = prefix.parent / filename
            if lock.as_posix() not in tracked:
                continue
            blob = artifacts.safe_git(
                ["cat-file", "blob", f"HEAD:{lock.as_posix()}"], cwd=worktree,
                env=artifacts._safe_git_env(), capture_output=True, check=True, timeout=30,
            ).stdout
            _parse_dependency_input(filename, blob)
            artifacts.safe_git(
                ["diff", "--cached", "--quiet", "HEAD", "--", lock.as_posix()], cwd=worktree,
                env=artifacts._safe_git_env(), capture_output=True, check=True, timeout=30,
            )
            if _matches_release_pin(worktree, lock, (len(blob), hashlib.sha256(blob).hexdigest())):
                return True
    except (OSError, ValueError, ComponentOpenError, subprocess.SubprocessError):
        return False
    return False


def is_regenerable_ignored_path(
    path: str,
    *,
    worktree: Path,
    tracked: set[str],
    ignored: set[str] | None = None,
    release_pins: Mapping[str, tuple[int, str]] | None = None,
    dependency_locks: dict[str, bool] | None = None,
) -> bool:
    """Classify regenerable output without traversing any symbolic link.

    A lockfile must be tracked, parseable and a local regular file. Environment contents
    without that proof remain output, including caches inside those environments.

    ``dependency_locks`` is one inventory's verdict per lock file or ``.venv`` directory
    (``True`` or a refusal), so every file below a dependency or environment directory reuses
    a single read and parse of its lock. The caller owns the dict and discards it with the
    inventory; ``None`` validates on every call.
    """
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts or not relative.parts:
        return False
    if relative.as_posix() in tracked:
        return False
    if ignored is None:
        from lu_machinery.orchestration import worktree_artifacts as artifacts

        ignored = set(artifacts._git_paths(worktree, "--others", "--ignored", "--exclude-standard"))
    if relative.as_posix() not in ignored:
        return False
    # Cheap established rebuild proofs avoid hashing dependency/build files.
    # Stores and arbitrary output still require an external byte comparison.
    if _matches_regenerable_pattern(relative, worktree, tracked, release_pins, dependency_locks):
        return True
    return _external_copy_matches(worktree, relative)


def _dependency_lock_is_valid(worktree: Path, lock: Path, tracked: set[str]) -> bool:
    """Prove a dependency directory's lock: tracked, a local regular file and valid format."""
    from lu_machinery.orchestration import worktree_artifacts as artifacts

    try:
        if lock.as_posix() not in tracked:
            return False
        content = artifacts._read_preserved_bytes(worktree / lock, root=worktree)
        if content.file_type != "regular":
            return False
        _parse_dependency_input(lock.name, content.payload)
        return True
    except (OSError, ValueError, ComponentOpenError):
        return False


def _matches_regenerable_pattern(
    relative: Path,
    worktree: Path,
    tracked: set[str],
    release_pins: Mapping[str, tuple[int, str]] | None,
    dependency_locks: dict[str, bool] | None = None,
) -> bool:
    # A dependency/environment directory cannot prove local database content.
    if _DATABASE_SUFFIXES.intersection(suffix.casefold() for suffix in relative.suffixes):
        return False
    venv_index = relative.parts.index(".venv") if ".venv" in relative.parts else None
    if venv_index is not None:
        from lu_machinery.orchestration import worktree_artifacts as artifacts

        prefix = Path(*relative.parts[:venv_index + 1])
        try:
            if dependency_locks is None:
                rebuildable = _venv_is_rebuildable(worktree, prefix, tracked)
            else:
                venv_key = prefix.as_posix()
                if venv_key not in dependency_locks:
                    dependency_locks[venv_key] = _venv_is_rebuildable(worktree, prefix, tracked)
                rebuildable = dependency_locks[venv_key]
            if not rebuildable:
                return False
            root_fd = artifacts._open_trusted_root(worktree)
            try:
                parent_fd, owned = artifacts._open_parent(root_fd, relative.parts[:-1])
                try:
                    fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
                    try:
                        info = os.fstat(fd)
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            return False
                        current_parent, current_owned = artifacts._open_parent(root_fd, relative.parts[:-1])
                        try:
                            current = os.stat(relative.name, dir_fd=current_parent, follow_symlinks=False)
                            return (
                                info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
                            ) == (
                                current.st_dev, current.st_ino, current.st_mode, current.st_size,
                                current.st_mtime_ns, current.st_ctime_ns,
                            )
                        finally:
                            if current_owned:
                                os.close(current_parent)
                    finally:
                        os.close(fd)
                finally:
                    if owned:
                        os.close(parent_fd)
            finally:
                os.close(root_fd)
        except (OSError, ValueError, ComponentOpenError):
            return False
    # Site candidates require a complete component walk before pattern matching.
    site_tree = relative.parts[:2] in {("site", "dist"), ("site", "public")} or relative.parts[:3] == (
        "site",
        "src",
        "data",
    )
    audit_state = relative.as_posix() in AUDIT_REFRESH_STATE_FILES
    if (
        not site_tree
        and not audit_state
        and not (REGENERABLE_CACHE_DIRECTORIES | {DEPENDENCY_DIRECTORY}) & set(relative.parts)
    ):
        return False
    current = worktree
    for index, part in enumerate(relative.parts):
        current /= part
        status = current.lstat()
        if stat.S_ISLNK(status.st_mode):
            return False
        if not (stat.S_ISDIR(status.st_mode) or stat.S_ISREG(status.st_mode)):
            return False
        if not site_tree and part == DEPENDENCY_DIRECTORY and stat.S_ISDIR(status.st_mode):
            lock = Path(*relative.parts[:index]) / "package-lock.json"
            # No traversal into dependency trees (which normally contain links). The lock proof
            # depends only on this directory, so it is made once and shared by every file below it.
            key = lock.as_posix()
            if dependency_locks is None:
                return _dependency_lock_is_valid(worktree, lock, tracked)
            if key not in dependency_locks:
                dependency_locks[key] = _dependency_lock_is_valid(worktree, lock, tracked)
            return dependency_locks[key]
        elif not site_tree and part in REGENERABLE_CACHE_DIRECTORIES and stat.S_ISDIR(status.st_mode):
            return True
    # Directories must still be inventoried: a descendant can be a symlink,
    # a tracked file, a database, or unlisted output. Never exempt a subtree.
    if audit_state:
        return stat.S_ISREG(status.st_mode) and status.st_size <= AUDIT_REFRESH_STATE_MAX_BYTES
    if stat.S_ISREG(status.st_mode) and _RELEASE_OUTPUT.fullmatch(relative.as_posix()):
        if release_pins is None:
            release_pins = committed_release_pins(worktree, tracked)
        pin = release_pins.get(relative.as_posix())
        return pin is not None and _matches_release_pin(worktree, relative, pin)
    return (
        stat.S_ISREG(status.st_mode)
        and not _DATABASE_SUFFIXES.intersection(suffix.casefold() for suffix in relative.suffixes)
        and _SITE_BUILD_OUTPUT.fullmatch(relative.as_posix()) is not None
    )


AUDIO_ARTIFACT_SUFFIXES = frozenset({".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac"})
_PLACED_WRAPPER_RE = re.compile(r"placed-[a-f0-9]{32}\Z")
_GIT_OID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_GIT_BUNDLE_HEADERS = (b"# v2 git bundle\n", b"# v3 git bundle\n")
_BARE_GIT_ENTRIES = frozenset({"HEAD", "config", "description", "hooks", "info", "objects", "refs", "packed-refs", "branches", "shallow"})
_ARTIFACT_GIT_TIMEOUT_S = 30  # not-a-parameter: local read-only git probe bound
_ARTIFACT_HASH_CHUNK = 1024 * 1024  # not-a-parameter: streaming SHA-256 buffer size


@dataclass(frozen=True)
class ArtifactProof:
    """Publication or reproducibility verdict for an ended task's ``.artifacts`` tree."""
    reclaimable: bool
    reason: str
    classes: tuple[str, ...] = ()
    fingerprint: tuple[tuple[str, tuple[int, ...]], ...] = ()


@dataclass
class PublishedArtifactRoots:
    """Trusted published repository checkouts and audio roots for one retention sweep."""
    repos: tuple[tuple[str, Path], ...] = ()
    audio_roots: tuple[Path, ...] = ()
    _refs: dict[Path, str | None] = field(default_factory=dict)
    _anc: dict[tuple[Path, str], bool] = field(default_factory=dict)
    _blobs: dict[tuple[Path, str], tuple[int, str] | None] = field(default_factory=dict)
    _pins: dict[Path, dict[str, tuple[int, str]]] = field(default_factory=dict)

    @classmethod
    def discover(cls, repos: Mapping[str, Any], *, state_anchor: Path) -> PublishedArtifactRoots:
        from lu_machinery.orchestration import fleet_repos
        found, seen = [], set()
        for key, row in sorted(repos.items()):
            with contextlib.suppress(fleet_repos.FleetRepoError, OSError, ValueError):
                _, co = fleet_repos.resolve_fleet_repo(key, primary_root=state_anchor, repos=repos, require_checkout=True)
                if not co.is_symlink() and co.is_dir() and (co / ".git").exists() and not (co / ".git").is_symlink() and (res := co.resolve()) not in seen:
                    seen.add(res)
                    found.append((getattr(row, "local_name", res.name), res))
        return cls(repos=tuple(found))

    @staticmethod
    def _git(cwd: Path, args: list[str], *, stat_integrity: bool = False) -> subprocess.CompletedProcess[bytes]:
        from lu_machinery.orchestration import worktree_artifacts as artifacts
        return artifacts.safe_git(args, cwd=cwd, env=artifacts._safe_git_env(), capture_output=True, check=False, stat_integrity=stat_integrity, timeout=_ARTIFACT_GIT_TIMEOUT_S)

    def published_ref(self, repo: Path) -> str | None:
        if repo not in self._refs:
            cands = ["refs/remotes/origin/main"]
            if (sym := self._git(repo, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"])).returncode == 0 and (t := sym.stdout.decode("utf-8", "strict").strip()).startswith("refs/remotes/origin/"):
                cands.append(t)
            self._refs[repo] = next((c for c in cands if self._git(repo, ["rev-parse", "--verify", "--quiet", f"{c}^{{commit}}"]).returncode == 0), None)
        return self._refs[repo]

    def commit_published_in(self, oid: str) -> Path | None:
        if _GIT_OID_RE.fullmatch(oid):
            for _, repo in self.repos:
                if (ref := self.published_ref(repo)) is not None:
                    if (k := (repo, oid)) not in self._anc:
                        self._anc[k] = self._git(repo, ["merge-base", "--is-ancestor", oid, ref]).returncode == 0
                    if self._anc[k]:
                        return repo
        return None

    def blob_digest(self, repo: Path, rel_posix: str) -> tuple[int, str] | None:
        if (k := (repo, rel_posix)) in self._blobs:
            return self._blobs[k]
        if (ref := self.published_ref(repo)) is None:
            return self._blobs.setdefault(k, None)
        tree = self._git(repo, ["ls-tree", "-z", ref, "--", rel_posix])
        meta, _, entry_path = (tree.stdout.split(b"\0", 1)[0] if tree.returncode == 0 else b"").partition(b"\t")
        parts = meta.split(b" ")
        if len(parts) != 3 or parts[0] not in {b"100644", b"100755"} or parts[1] != b"blob" or entry_path.decode("utf-8", "surrogateescape") != rel_posix:
            return self._blobs.setdefault(k, None)
        if (blob := self._git(repo, ["cat-file", "blob", parts[2].decode("ascii")])).returncode != 0:
            raise OSError("published blob unreadable")
        return self._blobs.setdefault(k, (len(blob.stdout), hashlib.sha256(blob.stdout).hexdigest()))

    def prove_bundle(self, parent_fd: int, name: str, path: Path) -> str | None:
        if not self.repos:
            return "task_deliverable"
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd), "rb") as fh:
            before = os.fstat(fh.fileno())
            if not stat.S_ISREG(before.st_mode) or not any(fh.read(32).startswith(h) for h in _GIT_BUNDLE_HEADERS):
                return "artifact_proof_failed"
        proc = self._git(self.repos[0][1], ["bundle", "list-heads", str(path)])
        if _file_identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != _file_identity(before) or proc.returncode != 0:
            return "artifact_proof_failed"
        lines = proc.stdout.decode("utf-8", "strict").splitlines()
        oids = [p[0] for ln in lines if len(p := ln.split()) == 2 and _GIT_OID_RE.fullmatch(p[0])]
        return "artifact_proof_failed" if not lines or len(oids) != len(lines) else (None if all(self.commit_published_in(o) for o in oids) else "task_deliverable")

    def prove_git_repo(self, dir_path: Path, *, bare: bool) -> str | None:
        if not self.repos:
            return "task_deliverable"
        from lu_machinery.orchestration import worktree_artifacts as artifacts
        git_dir = dir_path if bare else dir_path / ".git"
        if os.path.lexists(git_dir / "commondir"):
            return "artifact_proof_failed"
        if os.path.lexists(git_dir / "worktrees"):
            return "task_deliverable"
        cfg = artifacts._read_preserved_bytes(git_dir / "config", root=dir_path)
        if cfg.file_type != "regular" or any(p.search(cfg.payload.decode("utf-8", "strict")) for p in (artifacts._CONFIG_INDIRECTION_RE, artifacts._DANGEROUS_CONFIG_RE, artifacts._REDIRECTED_WORKTREE_RE)):
            return "artifact_proof_failed"
        if (stash := self._git(dir_path, ["rev-parse", "--verify", "--quiet", "refs/stash"])).returncode != 1:
            return "task_deliverable" if stash.returncode == 0 else "artifact_proof_failed"
        if not bare:
            st, ls_v = self._git(dir_path, ["status", "--porcelain=v1", "-z", "--untracked-files=all"], stat_integrity=True), self._git(dir_path, ["ls-files", "--stage", "-v", "-z"])
            if st.returncode != 0 or ls_v.returncode != 0:
                return "artifact_proof_failed"
            if st.stdout or any(e[:1].islower() or e[:1] == b"S" or e[2:8] == b"160000" for e in ls_v.stdout.split(b"\0") if e):
                return "task_deliverable"
            if ignored := artifacts._git_paths(dir_path, "--others", "--ignored", "--exclude-standard"):
                tracked, ignored_set, dep_locks = set(artifacts._git_paths(dir_path, "--cached")), set(ignored), dict[str, bool]()
                pins = committed_release_pins(dir_path, tracked)
                if any(not artifacts.is_disposable_path(Path(p), worktree=dir_path) and not is_regenerable_ignored_path(p, worktree=dir_path, tracked=tracked, ignored=ignored_set, release_pins=pins, dependency_locks=dep_locks) for p in ignored):
                    return "task_deliverable"
        head = self._git(dir_path, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
        refs = self._git(dir_path, ["for-each-ref", "--format=%(refname)%09%(symref)%09%(if)%(*objectname)%(then)%(*objectname)%(else)%(objectname)%(end)"])
        reflog = self._git(dir_path, ["rev-list", "--no-walk=unsorted", "HEAD", "--reflog"])
        if head.returncode or refs.returncode or reflog.returncode:
            return "artifact_proof_failed"
        rows = [ln.split("\t") for ln in refs.stdout.decode("utf-8", "strict").splitlines() if ln]
        ref_names = {r[0] for r in rows if len(r) == 3}
        if len(ref_names) != len(rows) or any(r[1] and r[1] not in ref_names for r in rows):
            return "artifact_proof_failed"
        oids = {head.stdout.decode("ascii").strip(), *(r[2] for r in rows if not r[1]), *(ln.strip() for ln in reflog.stdout.decode("ascii").splitlines() if ln)}
        return "artifact_proof_failed" if not oids or any(not _GIT_OID_RE.fullmatch(o) for o in oids) else (None if all(self.commit_published_in(o) for o in oids) else "task_deliverable")

    def prove_file(self, rel: Path, digest: tuple[int, str], *, repo_hint: str | None) -> str | None:
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            return None
        repos = [repo for name, repo in self.repos if repo_hint is None or name == repo_hint]
        if rel.suffix.casefold() in AUDIO_ARTIFACT_SUFFIXES:
            cands = [rel, *([Path("site/public") / rel] if rel.parts[0] == "audio" else [Path("site") / rel] if rel.parts[:2] == ("public", "audio") else [])]
            extra = [Path(*rel.parts[1:])] if rel.parts[0] == "audio" and len(rel.parts) > 1 else [Path(*rel.parts[3:])] if rel.parts[:3] == ("site", "public", "audio") and len(rel.parts) > 3 else []
            return "audio" if (any(self.blob_digest(r, c.as_posix()) == digest or (c.parts[:3] == ("site", "public", "audio") and _matches_release_pin(r, c, digest)) for r in repos for c in cands)
                               or any(_matches_release_pin(ar, c, digest) for ar in self.audio_roots for c in (rel, *extra))) else None
        cands, is_db = [rel, *([Path("site") / rel] if rel.parts[0] in {"dist", "public"} else [])], bool(_DATABASE_SUFFIXES.intersection(s.casefold() for s in rel.suffixes))
        for repo in repos:
            for cand in cands:
                posix = cand.as_posix()
                if self.blob_digest(repo, posix) == digest:
                    return "pages" if cand.parts[0] == "site" else "repositories"
                if not is_db and ((_SITE_BUILD_OUTPUT.fullmatch(posix) or _RELEASE_OUTPUT.fullmatch(posix)) and _matches_release_pin(repo, cand, digest)):
                    return "pages"
                if not is_db and _RELEASE_OUTPUT.fullmatch(posix):
                    if repo not in self._pins:
                        from lu_machinery.orchestration import worktree_artifacts as artifacts
                        self._pins[repo] = committed_release_pins(repo, set(artifacts._git_paths(repo, "--cached")))
                    if self._pins[repo].get(posix) == digest:
                        return "pages"
        return None


def artifact_tree_fingerprint(dir_fd: int, *, device: int, mount_id: int, prefix: str = "") -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Descriptor-safe tree identity snapshot; refuses links, special files and mounts."""
    from lu_machinery.common.task_scratch import fd_mount_id
    rows: list[tuple[str, tuple[int, ...]]] = []
    for name in sorted(os.listdir(dir_fd)):
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if info.st_dev != device or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError("unsafe_artifact_entry")
        rel = f"{prefix}/{name}" if prefix else name
        rows.append((rel, _file_identity(info)))
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                if _file_identity(os.fstat(child)) != _file_identity(info) or fd_mount_id(child) != mount_id:
                    raise ValueError("unsafe_artifact_entry")
                rows.extend(artifact_tree_fingerprint(child, device=device, mount_id=mount_id, prefix=rel))
            finally:
                os.close(child)
    return tuple(rows)


def prove_reclaimable_artifacts(parent_fd: int, name: str, path: Path, *, roots: PublishedArtifactRoots, expected_dev: int, expected_mount: int) -> ArtifactProof:
    """Prove every file in an ended task's ``.artifacts`` duplicates published or reproducible content."""
    from lu_machinery.common.task_scratch import fd_mount_id
    from lu_machinery.orchestration import worktree_artifacts as artifacts
    root_fd: int | None = None
    try:
        root_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        if os.fstat(root_fd).st_dev != expected_dev or fd_mount_id(root_fd) != expected_mount:
            return ArtifactProof(False, "artifact_proof_failed")
        if not (fp_before := artifact_tree_fingerprint(root_fd, device=expected_dev, mount_id=expected_mount)):
            return ArtifactProof(True, "past_floor", (), fp_before)
        if not roots.repos and not roots.audio_roots:
            return ArtifactProof(False, "task_deliverable")
        repo_names, classes = {local_name for local_name, _ in roots.repos}, set()

        def walk(cur_fd: int, cur_path: Path, rel_parts: tuple[str, ...], repo_hint: str | None) -> str | None:
            for child in sorted(os.listdir(cur_fd)):
                info, cpath = os.stat(child, dir_fd=cur_fd, follow_symlinks=False), cur_path / child
                if stat.S_ISDIR(info.st_mode):
                    sub_fd = os.open(child, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                    try:
                        names = set(os.listdir(sub_fd))
                        bare = (False if ".git" in names and stat.S_ISDIR(os.stat(".git", dir_fd=sub_fd, follow_symlinks=False).st_mode)
                                else True if {"HEAD", "objects", "refs", "config"} <= names <= _BARE_GIT_ENTRIES and (cfg := artifacts._read_preserved_bytes(cpath / "config", root=cpath)).file_type == "regular" and re.search(rb"(?mi)^\s*bare\s*=\s*true\b", cfg.payload)
                                else None)
                        if bare is not None:
                            if hold := roots.prove_git_repo(cpath, bare=bare):
                                return hold
                            classes.add("repositories")
                        elif hold := walk(sub_fd, cpath, () if not rel_parts and repo_hint is None and (_PLACED_WRAPPER_RE.fullmatch(child) or child in repo_names) else (*rel_parts, child), child if not rel_parts and repo_hint is None and child in repo_names else repo_hint):
                            return hold
                    finally:
                        os.close(sub_fd)
                elif child.endswith(".bundle"):
                    if hold := roots.prove_bundle(cur_fd, child, cpath):
                        return hold
                    classes.add("repositories")
                else:
                    with os.fdopen(os.open(child, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur_fd), "rb") as fh:
                        h, sz = hashlib.sha256(), 0
                        while chunk := fh.read(_ARTIFACT_HASH_CHUNK):
                            sz += len(chunk)
                            h.update(chunk)
                    if (cls := roots.prove_file(Path(*rel_parts, child), (sz, h.hexdigest()), repo_hint=repo_hint)) is None:
                        return "task_deliverable"
                    classes.add(cls)
            return None

        if (hold := walk(root_fd, path, (), None)) or not classes:
            return ArtifactProof(False, hold or "task_deliverable")
        if (fp_after := artifact_tree_fingerprint(root_fd, device=expected_dev, mount_id=expected_mount)) != fp_before:
            return ArtifactProof(False, "artifact_proof_failed")
        ordered = tuple(sorted(classes))
        return ArtifactProof(True, f"published_{ordered[0]}" if len(ordered) == 1 else "published_artifacts", ordered, fp_after)
    except (OSError, ValueError, RecursionError, ComponentOpenError, subprocess.SubprocessError):
        return ArtifactProof(False, "artifact_proof_failed")
    finally:
        if root_fd is not None:
            os.close(root_fd)


BACKUP_MANIFEST_SCHEMA = "lu.offsite_backup.task_results.v1"
BACKUP_DIGEST_FORMAT = "lu.dir_tree_sha256.v1"
MEDIA_RELEASE_LIST_SCHEMA = "task-results-media-releases.v1"
_HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")
_RFC3339_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z")
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_BACKUP_JSON_MAX_DEPTH = 64  # not-a-parameter: fixed JSON depth bound for local backup manifest
_BACKUP_MANIFEST_MAX_BYTES = 64 * 1024 * 1024  # not-a-parameter: local manifest read safety cap
_MEDIA_RELEASE_LIST_MAX_BYTES = 4 * 1024 * 1024  # not-a-parameter: local media release list read safety cap
_MEDIA_PROBE_BYTES = 8192  # not-a-parameter: header bytes inspected for media content signature
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"  # not-a-parameter: RFC 8878 Zstandard frame magic prefix
_ZSTD_SKIPPABLE_MAGIC_TAIL = b"\x2a\x4d\x18"  # not-a-parameter: RFC 8878 Zstandard skippable frame bytes 1..3
_MAX_ZST_MEDIA_INSPECT_BYTES = 2 * 1024 * 1024 * 1024  # not-a-parameter: decompression-bomb cap when inspecting .zst media
BACKUP_MANIFEST_MAX_AGE_SECONDS = 72 * 3600  # not-a-parameter: 72-hour backup manifest freshness limit (#3198)
WEEKLY_SNAPSHOT_MAX_AGE_SECONDS = 8 * 86400  # not-a-parameter: one weekly interval plus a day for publication (#3198)
BACKUP_MIN_FETCHBACK_DAYS = 28  # not-a-parameter: council-approved 28-day fetch-back guarantee (#3198)
BACKUP_CLOCK_SKEW_SECONDS = 300  # not-a-parameter: 5-minute clock skew guard on backup timestamps
LEAD_RESULTS_AGE_DAYS = 183  # not-a-parameter: six-month lead results retention floor (#3198)
MEDIA_HOLD_THRESHOLD_BYTES = 5_000_000  # not-a-parameter: council-approved 5 MB pre-rule media hold threshold (#3198)
MEDIA_RULE_CUTOFF_UTC = datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC)  # not-a-parameter: pre-rule media cutoff date (#3198)

_MEDIA_SUFFIXES = frozenset({
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".ts", ".m2ts", ".3gp", ".3g2", ".ogv",
    ".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".m4b", ".aac", ".wma", ".aiff", ".aif", ".mid", ".midi", ".amr",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".heic", ".heif", ".svg", ".svgz", ".ico", ".psd", ".raw", ".cr2", ".nef", ".dng",
    ".pdf",
})
_MEDIA_MAGIC = (
    b"%PDF-", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"II*\x00", b"MM\x00*",
    b"\x00\x00\x01\x00", b"\x00\x00\x02\x00", b"OggS", b"fLaC", b"ID3", b"MThd", b"\x1a\x45\xdf\xa3",
    b"FLV\x01", b"\x30\x26\xb2\x75\x8e\x66\xcf\x11", b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3", b"8BPS",
)
_NON_MEDIA_BINARY_PREFIXES = (
    b"\x1f\x8b", b"\x28\xb5\x2f\xfd", b"\xfd7zXZ\x00", b"BZh", b"SQLite format 3\x00",
    b"# v2 git bundle\n", b"# v3 git bundle\n", b"PACK", b"\xfftOc", b"\x7fELF", b"PAR1",
)


@dataclass(frozen=True)
class BackupRetentionPolicy:
    keep_daily: int
    keep_weekly: int
    prune_weekday: int


@dataclass(frozen=True)
class BackupFolderEntry:
    snapshot: str
    snapshot_started: datetime
    kept_until: date | None
    weekly: bool
    files: int
    bytes: int
    sha256: str
    excluded: tuple[dict[str, Any], ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class BackupManifest:
    snapshot: str = ""
    snapshot_started: datetime | None = None
    generated_at: datetime | None = None
    kept_until: date | None = None
    retention_policy: BackupRetentionPolicy | None = None
    folders: Mapping[str, BackupFolderEntry] = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class MediaReleaseList:
    approved: frozenset[str] = frozenset()
    error: str | None = None


@dataclass(frozen=True)
class DirTreeDigest:
    files: int
    total_bytes: int
    sha256: str
    newest_change: float
    media_bytes: int


@dataclass(frozen=True)
class BackupArtifactProof:
    reclaimable: bool
    reason: str
    snapshot: str = ""
    snapshot_started: datetime | None = None
    files: int = 0
    total_bytes: int = 0
    sha256: str = ""
    media_bytes: int = 0
    fingerprint: tuple[tuple[str, tuple[int, ...]], ...] = ()


def _parse_rfc3339(value: object) -> datetime | None:
    if not isinstance(value, str) or _RFC3339_RE.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _parse_iso_date(value: object) -> date | None:
    if not isinstance(value, str) or _ISO_DATE_RE.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def safe_backup_kept_until(snapshot_started: datetime, policy: BackupRetentionPolicy) -> date:
    """Last full UTC calendar date (inclusive) guaranteed to survive restic forget across week changes."""
    snap_date = snapshot_started.date()
    daily_until = snap_date + timedelta(days=max(0, policy.keep_daily - 1))
    weekly_until = snap_date + timedelta(days=(policy.keep_weekly - 1) * 7) if snap_date.weekday() == 6 and policy.keep_weekly >= 1 else daily_until
    kept_local = max(daily_until, weekly_until)
    first_unprotected_utc = (
        datetime(kept_local.year, kept_local.month, kept_local.day, tzinfo=snapshot_started.tzinfo)
        + timedelta(days=1)  # not-a-parameter: next calendar day midnight boundary
    ).astimezone(UTC)
    return first_unprotected_utc.date() - timedelta(days=1)  # not-a-parameter: inclusive calendar date offset


def backup_fetchback_sufficient(kept_until: date, *, as_of: datetime, min_days: int = BACKUP_MIN_FETCHBACK_DAYS) -> bool:
    """True iff the inclusive UTC date ``kept_until`` remains fetchable for at least ``min_days`` past ``as_of``."""
    end_exclusive = datetime(kept_until.year, kept_until.month, kept_until.day, tzinfo=UTC) + timedelta(days=1)  # not-a-parameter: exclusive UTC end-of-day boundary
    return end_exclusive >= as_of.astimezone(UTC) + timedelta(days=min_days)


def _read_regular_json(path: Path, *, max_bytes: int, max_depth: int) -> tuple[Any, str | None]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                return None, "unreadable"
            raw = stream.read(max_bytes + 1)
    except OSError:
        return None, "unreadable"
    if len(raw) > max_bytes:
        return None, "unreadable"
    try:
        return json_depth.loads(raw, max_depth=max_depth), None
    except (ValueError, RecursionError):
        return None, "unreadable"


def load_backup_manifest(path: Path | None, *, as_of: datetime, tasks_root: Path) -> BackupManifest:
    """Read and validate the local COMPLETE backup manifest; fail closed with an explicit reason."""
    if path is None:
        return BackupManifest(error="backup_manifest_missing")
    data, read_err = _read_regular_json(path, max_bytes=_BACKUP_MANIFEST_MAX_BYTES, max_depth=_BACKUP_JSON_MAX_DEPTH)
    if read_err == "missing":
        return BackupManifest(error="backup_manifest_missing")
    if read_err is not None or not isinstance(data, dict):
        return BackupManifest(error="backup_manifest_unreadable")
    if data.get("schema") != BACKUP_MANIFEST_SCHEMA or data.get("digest_format") != BACKUP_DIGEST_FORMAT:
        return BackupManifest(error="backup_manifest_invalid")
    pending, total, listed, folders_raw = data.get("folders_pending"), data.get("folders_total"), data.get("folders_listed"), data.get("folders")
    if (data.get("complete") is not True or data.get("status") != "COMPLETE"
            or "incomplete_reason" not in data or data["incomplete_reason"] is not None
            or type(pending) is not int or pending != 0 or type(total) is not int or type(listed) is not int
            or total < 0 or listed < 0 or not isinstance(folders_raw, dict) or listed != len(folders_raw) or total != listed):
        return BackupManifest(error="backup_manifest_incomplete")
    raw_root = data.get("tasks_root")
    if not isinstance(raw_root, str) or not raw_root:
        return BackupManifest(error="backup_manifest_invalid")
    try:
        if os.path.realpath(raw_root) != os.path.realpath(tasks_root):
            return BackupManifest(error="backup_manifest_wrong_root")
    except OSError:
        return BackupManifest(error="backup_manifest_wrong_root")
    snapshot, snapshot_started = data.get("snapshot"), _parse_rfc3339(data.get("snapshot_started"))
    generated_at, kept_until, policy_raw = _parse_rfc3339(data.get("generated_at")), _parse_iso_date(data.get("kept_until")), data.get("retention_policy")
    if (not isinstance(snapshot, str) or _HEX64_RE.fullmatch(snapshot) is None
            or snapshot_started is None or generated_at is None or not isinstance(policy_raw, dict)):
        return BackupManifest(error="backup_manifest_invalid")
    kd, kw, pw = policy_raw.get("keep_daily"), policy_raw.get("keep_weekly"), policy_raw.get("prune_weekday")
    if type(kd) is not int or type(kw) is not int or type(pw) is not int or kd < 0 or kw < 0 or not 0 <= pw <= 6:
        return BackupManifest(error="backup_manifest_invalid")
    as_of_utc, snap_utc, gen_utc = as_of.astimezone(UTC), snapshot_started.astimezone(UTC), generated_at.astimezone(UTC)
    skew = timedelta(seconds=BACKUP_CLOCK_SKEW_SECONDS)
    if gen_utc < snap_utc or snap_utc > as_of_utc + skew or gen_utc > as_of_utc + skew:
        return BackupManifest(error="backup_manifest_invalid")
    weekly = data.get("weekly") is True and snapshot_started.weekday() == 6
    max_age = WEEKLY_SNAPSHOT_MAX_AGE_SECONDS if weekly else BACKUP_MANIFEST_MAX_AGE_SECONDS
    if (as_of_utc - snap_utc).total_seconds() > max_age:
        return BackupManifest(error="backup_manifest_stale")
    policy = BackupRetentionPolicy(keep_daily=kd, keep_weekly=kw, prune_weekday=pw)
    if kept_until is None and (not weekly or "kept_until" in data):
        return BackupManifest(error="backup_manifest_invalid")
    if type(data.get("excluded_entries_recorded", True)) is not bool:
        return BackupManifest(error="backup_manifest_invalid")
    digest_only = weekly and data.get("excluded_entries_recorded") is False
    parsed_folders: dict[str, BackupFolderEntry] = {}
    for key, row in folders_raw.items():
        if not isinstance(key, str) or not key or key.startswith("/") or key.endswith("/") or "\x00" in key or ".." in Path(key).parts:
            return BackupManifest(error="backup_manifest_invalid")
        if not isinstance(row, dict):
            parsed_folders[key] = BackupFolderEntry("", snapshot_started, kept_until, False, 0, 0, "", (), "backup_entry_invalid")
            continue
        f_weekly, f_files, f_bytes, f_sha = row.get("weekly"), row.get("files"), row.get("bytes"), row.get("sha256")
        f_excl = row.get("excluded", [] if digest_only else None)
        if (not weekly or row.get("snapshot") != snapshot or row.get("snapshot_started") != data["snapshot_started"]
                or row.get("kept_until", ...) != data.get("kept_until", ...)
                or type(f_weekly) is not bool or type(f_files) is not int or f_files < 0
                or type(f_bytes) is not int or f_bytes < 0 or not isinstance(f_sha, str) or _HEX64_RE.fullmatch(f_sha) is None
                or not isinstance(f_excl, list) or any(not isinstance(item, dict) for item in f_excl)):
            parsed_folders[key] = BackupFolderEntry("", snapshot_started, kept_until, False, 0, 0, "", (), "backup_entry_invalid")
            continue
        parsed_folders[key] = BackupFolderEntry(snapshot, snapshot_started, kept_until, f_weekly, f_files, f_bytes, f_sha, tuple(f_excl))
    return BackupManifest(snapshot, snapshot_started, generated_at, kept_until, policy, parsed_folders)


def load_media_release_list(path: Path | None) -> MediaReleaseList:
    """Read an explicit lead-approval list for pre-rule >5 MB media folders; absent means none approved."""
    if path is None:
        return MediaReleaseList()
    data, read_err = _read_regular_json(path, max_bytes=_MEDIA_RELEASE_LIST_MAX_BYTES, max_depth=_BACKUP_JSON_MAX_DEPTH)
    if read_err is not None or not isinstance(data, dict) or data.get("schema") != MEDIA_RELEASE_LIST_SCHEMA or not isinstance(data.get("releases"), list):
        return MediaReleaseList(error="media_release_list_invalid")
    approved: set[str] = set()
    for item in data["releases"]:
        name = item if isinstance(item, str) else (item.get("path") or item.get("task")) if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip():
            return MediaReleaseList(error="media_release_list_invalid")
        approved.add(name.strip())
    return MediaReleaseList(approved=frozenset(approved))


def _is_plain_utf8(head: bytes) -> bool:
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError as exc:
        return exc.start >= max(0, len(head) - 3)


def _is_media_file(name: str, head: bytes, size: int) -> bool:
    """Classify film, sound, pictures, PDF, and unknown binary files (signature first, else suffix)."""
    if head.startswith(_MEDIA_MAGIC):
        return True
    if len(head) >= 12 and (
        (head[:4] == b"RIFF" and head[8:12] in {b"WEBP", b"WAVE", b"AVI "})
        or (head[:4] == b"FORM" and head[8:12] in {b"AIFF", b"AIFC"})
        or head[4:8] == b"ftyp"
    ):
        return True
    if len(head) >= 14 and head[:2] == b"BM" and head[6:10] == b"\x00\x00\x00\x00":
        return True
    if Path(name).suffix.casefold() in _MEDIA_SUFFIXES:
        return True
    if size <= 0 or _is_plain_utf8(head):
        return False
    return not (head.startswith(_NON_MEDIA_BINARY_PREFIXES) or (len(head) >= 12 and head[8:12] == b"DUCK"))


def _is_zstd_magic(head: bytes) -> bool:
    return head.startswith(_ZSTD_MAGIC) or (
        len(head) >= 4 and 0x50 <= head[0] <= 0x5F and head[1:4] == _ZSTD_SKIPPABLE_MAGIC_TAIL
    )


def _media_bytes_for_file(name: str, fh: BinaryIO, head: bytes, size: int) -> int:
    """Return media bytes for one regular file, looking through ``.zst`` streams (fail-closed if unreadable)."""
    is_zst_name = name.casefold().endswith(".zst")
    if not is_zst_name and not _is_zstd_magic(head):
        return size if _is_media_file(name, head, size) else 0
    inner_name = name[:-4] if is_zst_name else name
    unreadable_bytes = max(size, MEDIA_HOLD_THRESHOLD_BYTES + 1)
    try:
        fh.seek(0)
        inner_head = bytearray()
        unpacked_size = 0
        with zstd.ZstdFile(fh, mode="rb") as zf:
            while chunk := zf.read(_ARTIFACT_HASH_CHUNK):
                if len(inner_head) < _MEDIA_PROBE_BYTES:
                    inner_head.extend(chunk[: _MEDIA_PROBE_BYTES - len(inner_head)])
                unpacked_size += len(chunk)
                if unpacked_size > _MAX_ZST_MEDIA_INSPECT_BYTES:
                    return (
                        unpacked_size
                        if _is_media_file(inner_name, bytes(inner_head), unpacked_size)
                        else unreadable_bytes
                    )
    except (zstd.ZstdError, EOFError, OSError, ValueError):
        return unreadable_bytes
    if size > 0 and unpacked_size == 0:
        return unreadable_bytes
    inner_head_bytes = bytes(inner_head)
    if inner_name.casefold().endswith(".zst") or _is_zstd_magic(inner_head_bytes):
        return max(unpacked_size, unreadable_bytes)
    return unpacked_size if _is_media_file(inner_name, inner_head_bytes, unpacked_size) else 0


def dir_tree_digest(dir_fd: int, *, device: int, mount_id: int) -> DirTreeDigest:
    """Compute canonical ``lu.dir_tree_sha256.v1`` digest and media size via descriptor-safe walk."""
    from lu_machinery.common.task_scratch import fd_mount_id

    root_info = os.fstat(dir_fd)
    if root_info.st_dev != device or fd_mount_id(dir_fd) != mount_id:
        raise ValueError("unsafe_artifact_entry")
    entries: list[tuple[bytes, bytes]] = []
    files = total_bytes = media_bytes = 0
    newest_change = root_info.st_mtime

    def walk(cur_fd: int, prefix: str) -> None:
        nonlocal files, total_bytes, media_bytes, newest_change
        for name in sorted(os.listdir(cur_fd)):
            info = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
            if info.st_dev != device or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError("unsafe_artifact_entry")
            rel = f"{prefix}/{name}" if prefix else name
            rel_bytes = rel.encode("utf-8", "strict")
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                try:
                    held = os.fstat(child)
                    if _file_identity(held) != _file_identity(info) or fd_mount_id(child) != mount_id:
                        raise ValueError("unsafe_artifact_entry")
                    newest_change = max(newest_change, held.st_mtime, held.st_ctime)
                    entries.append((rel_bytes, b"dir\x00" + rel_bytes + b"\x00"))
                    walk(child, rel)
                finally:
                    os.close(child)
            else:
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur_fd), "rb") as fh:
                    before = os.fstat(fh.fileno())
                    if not stat.S_ISREG(before.st_mode) or _file_identity(before) != _file_identity(info):
                        raise ValueError("unsafe_artifact_entry")
                    file_hash, size, head = hashlib.sha256(), 0, b""
                    while chunk := fh.read(_ARTIFACT_HASH_CHUNK):
                        if len(head) < _MEDIA_PROBE_BYTES:
                            head += chunk[: _MEDIA_PROBE_BYTES - len(head)]
                        size += len(chunk)
                        file_hash.update(chunk)
                    file_media_bytes = _media_bytes_for_file(name, fh, head, size)
                    if _file_identity(os.fstat(fh.fileno())) != _file_identity(before) or size != before.st_size:
                        raise ValueError("artifact_changed_during_hash")
                newest_change = max(newest_change, before.st_mtime, before.st_ctime)
                files += 1
                total_bytes += size
                media_bytes += file_media_bytes
                entries.append((
                    rel_bytes,
                    b"file\x00" + rel_bytes + b"\x00" + str(size).encode("ascii") + b"\x00" + file_hash.hexdigest().encode("ascii") + b"\x00",
                ))

    walk(dir_fd, "")
    entries.sort(key=lambda item: item[0])
    tree_hash = hashlib.sha256(BACKUP_DIGEST_FORMAT.encode("ascii") + b"\x00")
    for _, record in entries:
        tree_hash.update(record)
    return DirTreeDigest(files, total_bytes, tree_hash.hexdigest(), newest_change, media_bytes)


def prove_backed_up_artifacts(
    parent_fd: int, name: str, rel_folder_key: str, *, task_id: str, manifest: BackupManifest,
    media_releases: MediaReleaseList, as_of: datetime, newest_finished: datetime,
    earliest_finished: datetime, expected_dev: int, expected_mount: int,
) -> BackupArtifactProof:
    """Prove a settled task's ``.artifacts`` folder matches a COMPLETE weekly backup kept >=28 more days."""
    from lu_machinery.common.task_scratch import fd_mount_id

    if manifest.error is not None:
        return BackupArtifactProof(False, manifest.error)
    if manifest.snapshot_started is None or manifest.retention_policy is None:
        return BackupArtifactProof(False, "backup_manifest_invalid")
    folder = manifest.folders.get(rel_folder_key)
    if folder is None:
        return BackupArtifactProof(False, "backup_folder_missing")
    if folder.error is not None:
        return BackupArtifactProof(False, folder.error)
    if folder.excluded:
        return BackupArtifactProof(False, "backup_has_excluded_files")
    policy = manifest.retention_policy
    if not folder.weekly or folder.snapshot_started.weekday() != 6:
        return BackupArtifactProof(False, "backup_not_weekly")
    if policy.keep_weekly < 7 or policy.keep_daily - 1 > (policy.keep_weekly - 1) * 7:
        return BackupArtifactProof(False, "backup_fetchback_too_short")
    try:
        guaranteed = safe_backup_kept_until(folder.snapshot_started, policy)
    except OverflowError:
        return BackupArtifactProof(False, "backup_entry_invalid")
    effective_until = folder.kept_until or guaranteed
    if effective_until > guaranteed or not backup_fetchback_sufficient(effective_until, as_of=as_of):
        return BackupArtifactProof(False, "backup_fetchback_too_short")
    if folder.snapshot_started.timestamp() <= newest_finished.timestamp():
        return BackupArtifactProof(False, "backup_predates_task_end")
    root_fd: int | None = None
    try:
        root_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        if os.fstat(root_fd).st_dev != expected_dev or fd_mount_id(root_fd) != expected_mount:
            return BackupArtifactProof(False, "artifact_proof_failed")
        fp_before = artifact_tree_fingerprint(root_fd, device=expected_dev, mount_id=expected_mount)
        digest = dir_tree_digest(root_fd, device=expected_dev, mount_id=expected_mount)
        fp_after = artifact_tree_fingerprint(root_fd, device=expected_dev, mount_id=expected_mount)
        if fp_after != fp_before:
            return BackupArtifactProof(False, "backup_folder_changed")
    except ValueError as exc:
        return BackupArtifactProof(False, "backup_folder_changed" if str(exc) == "artifact_changed_during_hash" else "artifact_proof_failed")
    except (OSError, RecursionError):
        return BackupArtifactProof(False, "artifact_proof_failed")
    finally:
        if root_fd is not None:
            os.close(root_fd)
    if digest.newest_change >= folder.snapshot_started.timestamp():
        return BackupArtifactProof(False, "backup_predates_file_change")
    if digest.files != folder.files or digest.total_bytes != folder.bytes or digest.sha256 != folder.sha256:
        return BackupArtifactProof(False, "backup_digest_mismatch")
    if earliest_finished.astimezone(UTC) < MEDIA_RULE_CUTOFF_UTC and digest.media_bytes > MEDIA_HOLD_THRESHOLD_BYTES:
        if media_releases.error is not None:
            return BackupArtifactProof(False, media_releases.error)
        if task_id not in media_releases.approved and rel_folder_key not in media_releases.approved:
            return BackupArtifactProof(False, "media_lead_approval_required")
    return BackupArtifactProof(
        True, "backed_up_weekly", folder.snapshot, folder.snapshot_started,
        digest.files, digest.total_bytes, digest.sha256, digest.media_bytes, fp_after,
    )

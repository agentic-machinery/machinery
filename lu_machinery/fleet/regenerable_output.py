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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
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

"""Import private lesson source files into the product's content-addressed vault."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Never

from ijson.backends import python as json_backend

from lu_machinery.common import json_depth
from lu_machinery.common.nofollow_walk import ComponentOpenError, open_directory_component, open_leaf_descriptor
from lu_machinery.common.repo_root import main_checkout_root, product_root
from lu_machinery.common.safe_open import safe_open_below

VAULT_RELATIVE = Path("data/raw/lesson-sources")
MANIFEST = "sources.jsonl"
INDEX = "index.jsonl"
UNKNOWN = "unknown"
CITATION_KEYS = ("url", "archive_url", "pages")
FILE_BUFFER = 1024 * 1024
SNIFF_BYTES = 64 * 1024  # not-a-parameter: fixed prefix supplied to the file signature reader.
METADATA_DEPTH = 8  # not-a-parameter: nesting bound for the fixed index and citation schemas.
GEOJSON_DEPTH = 64  # not-a-parameter: fixed nesting bound for the geographic JSON parser.
GEOJSON_BYTES = 64 * 1024 * 1024  # not-a-parameter: bounds a geographic JSON document's parser input.
SNIFF_TIMEOUT_SECONDS = 10  # not-a-parameter: watchdog for classifying the fixed-size byte prefix.
TEXT_LAYER_TIMEOUT_SECONDS = 30  # not-a-parameter: fixed effort for advisory text extraction before recording unknown.
SUFFIXES = {
    "application/pdf": ".pdf",
    "image/vnd.djvu": ".djvu",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/tiff": ".tiff",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
    "image/jp2": ".jp2",
    "image/avif": ".avif",
    "image/heif": ".heif",
    "image/heic": ".heic",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/x-wav": ".wav",
    "audio/wav": ".wav",
    "audio/x-aiff": ".aiff",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/amr": ".amr",
    "audio/x-hx-aac-adts": ".aac",
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "application/geo+json": ".geojson",
}
GEOJSON_FIELDS = {
    "FeatureCollection": "features",
    "GeometryCollection": "geometries",
    "Point": "coordinates",
    "MultiPoint": "coordinates",
    "LineString": "coordinates",
    "MultiLineString": "coordinates",
    "Polygon": "coordinates",
    "MultiPolygon": "coordinates",
}


class Refused(ValueError):
    """Unusable input or vault state."""


class CountsParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise Refused


@contextlib.contextmanager
def _directories(
    anchor: int | None, parts: tuple[str, ...], *, create: bool = False, device: int | None = None,
) -> Iterator[int]:
    fd = open_directory_component(None, "/") if anchor is None else os.dup(anchor)
    try:
        for part in parts:
            if part == "..":
                raise Refused
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = open_directory_component(fd, part)
            os.close(fd)
            fd = child
            if device is not None and os.fstat(fd).st_dev != device:
                raise Refused
        yield fd
    finally:
        os.close(fd)


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextlib.contextmanager
def _input_file(parent: int, name: str, device: int) -> Iterator[io.BufferedReader]:
    leaf, info = open_leaf_descriptor(parent, name)
    try:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != device:
            raise Refused
        with open(f"/proc/self/fd/{leaf}", "rb") as stream:
            yield stream
            if (
                _signature(os.fstat(stream.fileno())) != _signature(info)
                or _signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _signature(info)
            ):
                raise Refused
    finally:
        os.close(leaf)


def _geojson(stream: io.BufferedReader) -> bool:
    data = stream.read(GEOJSON_BYTES + 1)
    if len(data) > GEOJSON_BYTES:
        raise Refused
    depth = 0
    key = None
    kind = None
    fields = set()
    for event, value in json_backend.basic_parse(data, use_float=True):
        if depth == 1 and event == "map_key":
            key = value
            continue
        if depth == 1 and key is not None:
            if key == "type" and event == "string":
                kind = value
            if (key in {"features", "geometries", "coordinates"} and event == "start_array") or (
                key == "geometry" and event in {"null", "start_map"}
            ):
                fields.add(key)
            key = None
        if event in {"start_map", "start_array"}:
            depth += 1
            if depth > GEOJSON_DEPTH:
                raise Refused
        elif event in {"end_map", "end_array"}:
            depth -= 1
    if kind == "Feature":
        return "geometry" in fields
    return kind is not None and GEOJSON_FIELDS.get(kind) in fields


def _media_type(stream: io.BufferedReader) -> str:
    result = subprocess.run(
        ["file", "--brief", "--mime-type", "-"], input=stream.read(SNIFF_BYTES),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=SNIFF_TIMEOUT_SECONDS,
    )
    media_type = result.stdout.decode("ascii").strip()
    stream.seek(0)
    if media_type in {"application/json", "application/geo+json", "text/plain"}:
        # A first-byte sample of a large GeoJSON file can look like plain text.
        prefix = stream.read(SNIFF_BYTES).lstrip()
        stream.seek(0)
        json_object = prefix.startswith(b"{") and prefix[1:].lstrip().startswith(b'"')
        if media_type != "text/plain" or json_object:
            try:
                geojson = _geojson(stream)
            except Exception as error:
                # The decoder only reads this input. Its errors refuse this file
                # and leave the batch free to publish other verified objects.
                raise Refused from error
            finally:
                stream.seek(0)
            if not geojson:
                raise Refused
            media_type = "application/geo+json"
    if media_type not in SUFFIXES:
        raise Refused
    return media_type


def _text_layer(stream: io.BufferedReader | io.BufferedRandom, media_type: str) -> bool | str:
    if media_type not in {"application/pdf", "image/vnd.djvu"}:
        return False if media_type.startswith("image/") and media_type != "image/svg+xml" else UNKNOWN
    fd = stream.fileno()
    path = f"/proc/self/fd/{fd}"
    try:
        with tempfile.TemporaryFile() as output:
            if media_type == "application/pdf":
                subprocess.run(
                    ["pdftotext", path, "-"], pass_fds=(fd,), stdout=output,
                    stderr=subprocess.DEVNULL, timeout=TEXT_LAYER_TIMEOUT_SECONDS, check=True,
                )
            else:
                subprocess.run(
                    ["djvutxt", path], pass_fds=(fd,), stdout=output,
                    stderr=subprocess.DEVNULL, timeout=TEXT_LAYER_TIMEOUT_SECONDS, check=True,
                )
            output.seek(0)
            return any(block.strip() for block in iter(lambda: output.read(FILE_BUFFER), b""))
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN


@contextlib.contextmanager
def _staged(directory: int) -> Iterator[tuple[str, io.BufferedRandom]]:
    name = f".incoming-{uuid.uuid4().hex}"
    fd = safe_open_below(directory, name, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "w+b") as stream:
            yield name, stream
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)


def _read_index(directory: int | None) -> dict[str, dict]:
    if directory is None:
        return {}
    try:
        fd = safe_open_below(directory, INDEX, os.O_RDONLY)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, encoding="utf-8") as stream:
        entries = {}
        for line in stream:
            row = json_depth.loads(line, max_depth=METADATA_DEPTH)
            if not isinstance(row, dict):
                raise Refused
            digest = row.get("sha256")
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None or digest in entries:
                raise Refused
            media_type = row.get("type")
            if not isinstance(media_type, str) or media_type not in SUFFIXES or not isinstance(row.get("citations"), list):
                raise Refused
            entries[digest] = row
        return entries


def _write_index(directory: int, entries: dict[str, dict]) -> None:
    # Make the objects durable before making any index entry visible.
    os.fsync(directory)
    with _staged(directory) as (temp, stream):
        for row in entries.values():
            stream.write((json.dumps(row, ensure_ascii=True) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())
        os.replace(temp, INDEX, src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)


def _citation_manifest(directory: int, device: int) -> dict[str, list[dict]]:
    try:
        with _input_file(directory, MANIFEST, device) as stream:
            rows: dict[str, list[dict]] = {}
            for line in stream:
                row = json_depth.loads(line, max_depth=METADATA_DEPTH)
                if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                    raise Refused
                path = Path(row["path"])
                if path.is_absolute() or ".." in path.parts or not path.parts:
                    raise Refused
                if any(not isinstance(row.get(key, UNKNOWN), str) or not row.get(key, UNKNOWN)
                       for key in ("url", "archive_url")):
                    raise Refused
                pages = row.get("pages", UNKNOWN)
                if pages != UNKNOWN and (
                    not isinstance(pages, list) or any(
                        not isinstance(page, dict) or set(page) != {"kind", "slug"}
                        or not all(isinstance(value, str) and value for value in page.values())
                        for page in pages
                    )
                ):
                    raise Refused
                rows.setdefault(path.as_posix(), []).append({key: row.get(key, UNKNOWN) for key in CITATION_KEYS})
            return rows
    except FileNotFoundError:
        return {}


def _vault_ignore(directory: int) -> None:
    # Install the ignore before writing any source names or bytes. The local
    # ignore is part of the private vault and works after a backup restore.
    try:
        fd = safe_open_below(directory, ".gitignore", os.O_RDONLY)
    except FileNotFoundError:
        with _staged(directory) as (temp, stream):
            stream.write(b"*\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, ".gitignore", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    else:
        with os.fdopen(fd, "rb") as stream:
            if stream.read(3) != b"*\n":
                raise Refused


def _check_object(directory: int, name: str, digest: str, probe_type: str | None) -> tuple[bool, bool | str]:
    try:
        fd = safe_open_below(directory, name, os.O_RDONLY)
    except FileNotFoundError:
        return False, UNKNOWN
    with os.fdopen(fd, "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise Refused
        return True, _text_layer(stream, probe_type) if probe_type is not None else UNKNOWN


def _visit(
    parent: int, relative: Path, device: int, vault: tuple[int, int] | None,
) -> Iterator[tuple[int, Path] | None]:
    try:
        with _directories(parent, relative.parts[:-1], device=device) as directory:
            info = os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                yield directory, relative
                return
            with _directories(directory, (relative.name,), device=device) as child:
                held = os.fstat(child)
                if (held.st_dev, held.st_ino) == vault:
                    raise Refused
                for name in sorted(os.listdir(child)):
                    if name == MANIFEST:
                        yield None
                    else:
                        for item in _visit(child, Path(name), device, vault):
                            yield None if item is None else (item[0], relative / item[1])
    except (OSError, ComponentOpenError, Refused):
        yield None


def _selection(
    parent: int, root: Path, selected: list[str], device: int, vault: int | None,
) -> Iterator[tuple[int, Path] | None]:
    info = os.fstat(vault) if vault is not None else None
    identity = (info.st_dev, info.st_ino) if info is not None else None
    for spec in selected:
        path = Path(spec)
        if path.is_absolute():
            if not path.is_relative_to(root):
                yield None
                continue
            path = path.relative_to(root)
        if not path.parts or ".." in path.parts or path.name == MANIFEST:
            yield None
        else:
            yield from _visit(parent, path, device, identity)


def _store(
    parent: int, path: Path, device: int, vault: int | None, dry: bool, entries: dict[str, dict], citations: list[dict],
) -> tuple[bool, bool]:
    with contextlib.ExitStack() as stack:
        with _input_file(parent, path.name, device) as source:
            media_type = _media_type(source)
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            row = entries.get(digest)
            name = digest + SUFFIXES[row["type"] if row is not None else media_type]
            size = os.fstat(source.fileno()).st_size
            text_layer: bool | str = UNKNOWN
            temp = None
            stored = False
            if vault is not None:
                probe_type = media_type if not dry and (row is None or row.get("text_layer") == UNKNOWN) else None
                stored, text_layer = _check_object(vault, name, digest, probe_type)
            if vault is not None and not stored and not dry:
                temp, target = stack.enter_context(_staged(vault))
                source.seek(0)
                shutil.copyfileobj(source, target, FILE_BUFFER)
                target.flush()
                target.seek(0)
                if hashlib.file_digest(target, "sha256").hexdigest() != digest:
                    raise Refused
                os.fsync(target.fileno())
                text_layer = _text_layer(target, media_type)
        # The input's identity and metadata have been checked after the final
        # read, including the independent hash of the staged copy.
        if vault is not None and temp is not None:
            os.replace(temp, name, src_dir_fd=vault, dst_dir_fd=vault)
            if row is not None:
                # The index already exists and may not need a rewrite.
                os.fsync(vault)
    is_new = row is None
    if row is None:
        row = entries[digest] = {
            "sha256": digest, "size": size, "type": media_type, "text_layer": UNKNOWN,
            "date": datetime.now(UTC).date().isoformat(), "citations": [],
        }
    updated = is_new
    if row.get("text_layer") == UNKNOWN and text_layer != UNKNOWN:
        row["text_layer"] = text_layer
        updated = True
    for citation in citations:
        if citation not in row["citations"]:
            row["citations"].append(citation)
            updated = True
    return is_new, updated


@contextlib.contextmanager
def _vault(project: Path, dry: bool) -> Iterator[int | None]:
    with contextlib.ExitStack() as stack:
        try:
            fd = stack.enter_context(_directories(None, (project / VAULT_RELATIVE).parts[1:], create=not dry))
        except FileNotFoundError:
            if not dry:
                raise
            yield None
            return
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refused
        fcntl.flock(fd, fcntl.LOCK_SH if dry else fcntl.LOCK_EX)
        if not dry:
            _vault_ignore(fd)
        yield fd


def _import_selected(
    base: int, root: Path, selected: list[str], vault: int | None, dry: bool, *, scan_all: bool = False,
) -> tuple[int, int, int]:
    info = os.fstat(base)
    if vault is not None and os.path.samestat(info, os.fstat(vault)):
        raise Refused
    entries = _read_index(vault)
    manifest = _citation_manifest(base, info.st_dev)
    unmatched = set(manifest) if scan_all else set()
    new = known = refused = 0
    changed = False
    for candidate in _selection(base, root, selected, info.st_dev, vault):
        if candidate is None:
            refused += 1
            continue
        parent, relative = candidate
        relative_name = relative.as_posix()
        unmatched.discard(relative_name)
        details = manifest.get(relative_name) or [dict.fromkeys(CITATION_KEYS, UNKNOWN)]
        citations = [dict(detail, original_path=str(root / relative)) for detail in details]
        try:
            is_new, updated = _store(parent, relative, info.st_dev, vault, dry, entries, citations)
        except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
            refused += 1
        else:
            new += is_new
            known += not is_new
            changed |= updated
    if changed and vault is not None and not dry:
        _write_index(vault, entries)
    refused += sum(len(manifest[path]) for path in unmatched)
    return new, known, refused


def _run(args: argparse.Namespace) -> tuple[int, int, int]:
    project = main_checkout_root(product_root(args.project_root))
    incoming = args.input.absolute()
    if not incoming.name or incoming.is_relative_to(project / VAULT_RELATIVE):
        raise Refused
    with _directories(None, incoming.parent.parts[1:]) as parent, _vault(project, args.dry_run) as vault:
        info = os.stat(incoming.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            selected = [incoming.name, *(str(Path(name).absolute()) for name in args.files)]
            return _import_selected(parent, incoming.parent, selected, vault, args.dry_run)
        with _directories(parent, (incoming.name,)) as base:
            selected = args.files or [name for name in sorted(os.listdir(base)) if name != MANIFEST]
            return _import_selected(base, incoming, selected, vault, args.dry_run, scan_all=not args.files)


def main(argv: list[str] | None = None) -> int:
    parser = CountsParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, help="learn-ukrainian product root (default: LU_PRODUCT_ROOT)")
    parser.add_argument("--dry-run", action="store_true", help="count without writing anything")
    parser.add_argument("input", type=Path, help="downloaded file or folder")
    parser.add_argument("files", nargs="*", help="additional files or selections under the input folder")
    try:
        new, known, refused = _run(parser.parse_args(argv))
    except (OSError, ValueError, TypeError, KeyError, ComponentOpenError, RecursionError):
        print("new=0 known=0 refused=1")
        return 2
    print(f"new={new} known={known} refused={refused}")
    return int(bool(refused))


if __name__ == "__main__":
    raise SystemExit(main())

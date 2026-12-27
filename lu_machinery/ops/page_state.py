"""Page evidence rules shared by publication and the Monitor. No network or task lookups."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env

VERSIONED = re.compile(r"(?:(?:bio|hist)/[a-z0-9]+(?:-[a-z0-9]+)*|a1/lesson-[0-9]{2,})")
DIGEST = re.compile("[a-f0-9]{64}")


class Invalid(ValueError):
    """Fixed, public-safe reason for refusing a record."""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Invalid("duplicate field")
    return obj


def _nonfinite(_: str) -> None:
    raise Invalid("invalid number")


def decode(raw: bytes | str, *, max_depth: int) -> Any:
    try:
        return json_depth.loads(raw, max_depth=max_depth, object_pairs_hook=_unique, parse_constant=_nonfinite)
    except Invalid:
        raise
    except (ValueError, RecursionError) as exc:
        raise Invalid("damaged JSON") from exc


def day(value: object) -> date:
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError as exc:
        raise Invalid("impossible date") from exc
    if parsed.isoformat() != value or parsed > datetime.now(UTC).date():
        raise Invalid("invalid or future date")
    return parsed


def directories(page: str) -> list[str]:
    if not VERSIONED.fullmatch(page):
        raise Invalid("invalid versioned page")
    kind, slug = page.split("/")
    if kind == "a1":
        return [f"site/src/data/a1/lessons/{slug}", f"site/public/audio/{page}"]
    folder = "bio/entries" if kind == "bio" else "history/lessons"
    return [f"site/src/data/{folder}/{slug}"]


def local_inputs(root: Path, page: str, *, timeout: float) -> Iterable[str]:
    """Use the checkout's files, including untracked edits but excluding ignored scratch."""
    folders = directories(page)
    if (root / ".git").exists():
        data = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *folders],
            cwd=root, env=sanitized_git_env(), timeout=timeout, stderr=subprocess.DEVNULL,
        )
        files = [root / name.decode() for name in data.split(b"\0") if name]
    else:
        files = [item for folder in folders for item in (root / folder).rglob("*") if not item.is_dir() or item.is_symlink()]
    for path in files:
        if path.resolve() != path.absolute() or not path.is_file():
            raise Invalid("linked or missing page input")
        yield path.relative_to(root).as_posix()


def fingerprint(page: str, paths: Iterable[str], read: Callable[[str], bytes | None]) -> str:
    """Match scripts/review/page_versions.py's Path order and exact byte hashes."""
    hashes = {}
    for path in sorted(paths, key=Path):
        data = read(path)
        if data is None or path in hashes:
            raise Invalid("missing or duplicate page input")
        hashes[path] = hashlib.sha256(data).hexdigest()
    if not hashes:
        raise Invalid("no page inputs")
    return hashlib.sha256(json.dumps([page, hashes], separators=(",", ":")).encode()).hexdigest()


def versions(page: str, raw: bytes | None, current_digest: Callable[[], str], *, max_depth: int) -> dict[str, Any]:
    if raw is None:
        raise Invalid("missing version index")
    data = decode(raw, max_depth=max_depth)
    if not isinstance(data, dict) or set(data) != {"schema", "page", "selected", "kept"}:
        raise Invalid("unknown or missing version fields")
    if data["schema"] != "page-versions.v1" or data["page"] != page or not isinstance(data["kept"], list):
        raise Invalid("wrong version schema, page or kept editions")
    seen = set()
    for i, row in enumerate([data["selected"], *data["kept"]]):
        fields = {"version", "date", "change", "sha256"}
        if i:
            fields.add("state")
        if not isinstance(row, dict) or set(row) - {"proof"} != fields or not all(isinstance(row[k], str) for k in fields):
            raise Invalid("unknown, missing or invalid edition fields")
        if i and row["state"] not in ("waiting", "former"):
            raise Invalid("invalid kept state")
        if not re.fullmatch(r"0\.9|[1-9][0-9]*\.(?:0|[1-9][0-9]*)", row["version"]):
            raise Invalid("invalid version number")
        day(row["date"])
        note = row["change"].replace("\u00a0", " ").replace("\u202f", " ")
        if not note.isprintable() or not re.fullmatch(r"[^!?<>]{1,199}[.!?]", note) or note != note.strip():
            raise Invalid("invalid change description")
        if not DIGEST.fullmatch(row["sha256"]) or row["sha256"] in seen:
            raise Invalid("invalid or duplicate edition digest")
        seen.add(row["sha256"])
        if "proof" in row:
            proof = row["proof"]
            if (row["version"] == "0.9" or not isinstance(proof, dict) or set(proof) != {"head", "sha256", "inputs_sha256"}
                    or not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{40}" if k == "head" else DIGEST, v)
                               for k, v in proof.items())):
                raise Invalid("invalid publication reference")
    if data["selected"]["sha256"] != current_digest():
        raise Invalid("edition does not match page inputs")
    return {"selected": data["selected"], "kept": data["kept"]}


def local_versions(root: Path, page: str, raw: bytes | None, *, timeout: float, max_depth: int) -> dict[str, Any]:
    paths = local_inputs(root, page, timeout=timeout)
    return versions(page, raw, lambda: fingerprint(page, paths, lambda p: (root / p).read_bytes()), max_depth=max_depth)

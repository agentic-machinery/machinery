"""Run a product pre-commit entry point named in product data (#12504, step 4 S8).

The lesson-schema and Atlas lexicon-fingerprint hooks regenerate committed
files with product code. Machinery does not import that code. The product
names each hook's entry point in one data file,
``scripts/build/pre_commit_entry_points.v1.json``, and this module is the only
reader: it validates the file, imports the named module through the shared
``scripts.ops.product_entry.load_configured_module`` boundary (which refuses
SQLite modules) and calls the named function with the recorded arguments.

The file is trusted because of where it is read from: the committing checkout
(primary or linked worktree) when its Git repository identity matches the bound
product checkout that ``lu_machinery.common.repo_root.product_root`` selects
(C-4746), and the named module must come from that same committing checkout.
Commits from any other repository, with mismatched ``GIT_DIR`` / ``GIT_WORK_TREE``
/ ``GIT_COMMON_DIR``, or outside a valid worktree fail closed with
:class:`EntryPointError`. Changing an entry point is a reviewed commit to that
file.

Fail closed. :func:`load_entry_point` raises :class:`EntryPointError` when the
file is missing, a symlink, not a regular file or too large; is not strict
UTF-8 JSON (a duplicate key or a non-finite number counts); has another
schema, schema version or origin; carries a missing or unknown field in any
entry; has any entry outside ``scripts.<module>:<function>`` or with an
argument that is not a string; or does not list the requested hook. Every
entry is checked, not only the requested one. :func:`run_entry_point` also raises it when the named
function is missing or does not return an integer exit code.

Example:
  .venv/bin/python -c "from scripts.pre_commit.product_entry import load_entry_point as l; print(l('lesson-schema-drift'))"
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import ProductRootError, product_root, resolve_path
from lu_machinery.guardrails.worktree_containment import (
    NotAGitRepositoryError,
    resolve_main_root_without_git,
)
from lu_machinery.ops.product_entry import load_configured_module

SCHEMA = "learn-ukrainian.pre-commit-entry-points"
SCHEMA_VERSION = 1
ENTRY_POINTS_REL = "scripts/build/pre_commit_entry_points.v1.json"
MAX_BYTES = 16 * 1024

_TOP_FIELDS = frozenset({"schema", "schema_version", "origin", "entry_points"})
_ENTRY_FIELDS = frozenset({"entry_point", "argv"})
_IDENTIFIER = r"[a-z_][a-z0-9_]*"
_ENTRY_POINT_RE = re.compile(rf"(scripts(?:\.{_IDENTIFIER})+):({_IDENTIFIER})\Z")


class EntryPointError(ValueError):
    """The entry-point file or the requested hook refused."""


@dataclass(frozen=True)
class EntryPoint:
    module: str
    function: str
    argv: tuple[str, ...]


def _read(path: Path) -> Any:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise EntryPointError(f"cannot read {path}: {exc.strerror}") from None
    if not stat.S_ISREG(info.st_mode):
        raise EntryPointError(f"{path} is not a regular file (symlinks are refused)")
    if info.st_size > MAX_BYTES:
        raise EntryPointError(f"{path} is larger than {MAX_BYTES} bytes")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise EntryPointError(f"cannot read {path}: {exc.strerror}") from None
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise EntryPointError(f"{path} changed while it was opened")
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise EntryPointError(f"{path} is larger than {MAX_BYTES} bytes")

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in pairs]
        if len(keys) != len(set(keys)):
            raise EntryPointError(f"{path} repeats a key")
        return dict(pairs)

    def no_constants(token: str) -> Any:
        raise EntryPointError(f"{path} has a non-finite number {token}")

    try:
        return json_depth.loads(data.decode("utf-8"), object_pairs_hook=no_duplicates, parse_constant=no_constants, max_depth=512)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EntryPointError(f"{path} is not UTF-8 JSON: {exc}") from None


def _fields(value: Any, expected: frozenset[str], where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != expected:
        raise EntryPointError(f"{where} must have exactly the fields {', '.join(sorted(expected))}")
    return value


def _resolve_existing_dir(path: Path, label: str) -> Path:
    try:
        physical = resolve_path(path, strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise EntryPointError(f"{label} ({path}) cannot be resolved: {exc}") from None
    if not physical.is_dir():
        raise EntryPointError(f"{label} ({path}) is not a directory")
    return physical


def _validated_checkout(checkout: Path, label: str) -> tuple[Path, Path, Path]:
    """Return ``(checkout, primary, git_dir)`` for a physical Git checkout root, or fail closed."""
    physical = _resolve_existing_dir(checkout, label)
    try:
        primary = resolve_main_root_without_git(physical)
    except NotAGitRepositoryError as exc:
        raise EntryPointError(f"{label} ({physical}) is not a valid Git checkout: {exc}") from None
    if os.path.lexists(primary / ".git" / "commondir"):
        raise EntryPointError(f"{label} ({physical}) primary has an unexpected .git/commondir")
    dotgit = physical / ".git"
    try:
        expected = dotgit.lstat()
    except OSError as exc:
        raise EntryPointError(f"{label} ({physical}) .git cannot be inspected: {exc.strerror}") from None
    if stat.S_ISDIR(expected.st_mode):
        git_dir = dotgit
        if git_dir != primary / ".git":
            raise EntryPointError(f"{label} ({physical}) .git disagrees with primary {primary}")
    elif stat.S_ISREG(expected.st_mode):
        try:
            descriptor = os.open(
                dotgit,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
            )
            with os.fdopen(descriptor, "rb") as handle:
                opened = os.fstat(handle.fileno())
                if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                    expected.st_dev,
                    expected.st_ino,
                ):
                    raise EntryPointError(f"{label} ({physical}) .git changed while it was opened")
                raw = handle.read(4097)
        except OSError as exc:
            raise EntryPointError(f"{label} ({physical}) .git link cannot be read: {exc.strerror}") from None
        if len(raw) > 4096 or b"\x00" in raw:
            raise EntryPointError(f"{label} ({physical}) .git link is malformed")
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise EntryPointError(f"{label} ({physical}) .git link is not UTF-8: {exc}") from None
        if len(lines) != 1 or not lines[0].strip().startswith("gitdir:"):
            raise EntryPointError(f"{label} ({physical}) .git is not a gitdir link")
        git_dir = Path(os.path.normpath(physical / lines[0].strip().removeprefix("gitdir:").strip()))
        if git_dir.parent != primary / ".git" / "worktrees":
            raise EntryPointError(f"{label} ({physical}) .git link disagrees with primary {primary}")
    else:
        raise EntryPointError(f"{label} ({physical}) .git is neither a directory nor a regular file")
    return physical, primary, git_dir


def _find_enclosing_checkout(start: Path) -> Path:
    """Return the nearest enclosing Git checkout root for ``start``, refusing paths inside ``.git``."""
    physical = _resolve_existing_dir(start, "committing working directory")
    for candidate in (physical, *physical.parents):
        dotgit = candidate / ".git"
        try:
            dotgit.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise EntryPointError(f"cannot inspect {dotgit}: {exc.strerror}") from None
        if physical == dotgit or physical.is_relative_to(dotgit):
            raise EntryPointError(
                f"committing working directory ({physical}) is inside .git metadata, not a working tree"
            )
        return candidate
    raise EntryPointError(f"committing working directory ({physical}) is not inside a Git checkout")


def _env_path(name: str, base: Path) -> Path | None:
    raw = os.environ.get(name, "")
    if not raw:
        return None
    if "\x00" in raw:
        raise EntryPointError(f"{name} contains a NUL byte")
    path = Path(raw)
    candidate = path if path.is_absolute() else base / path
    return _resolve_existing_dir(candidate, name)


def _product_checkout() -> Path:
    """Return the committing checkout when it is a worktree of the bound product repository."""
    try:
        bound = product_root()
    except ProductRootError as exc:
        raise EntryPointError(str(exc)) from None
    _, bound_primary, _ = _validated_checkout(bound, "bound product checkout")
    try:
        cwd = Path.cwd()
    except OSError as exc:
        raise EntryPointError(f"cannot determine current working directory: {exc.strerror}") from None
    work_tree = _env_path("GIT_WORK_TREE", cwd)
    candidate = work_tree if work_tree is not None else _find_enclosing_checkout(cwd)
    checkout, primary, expected_git_dir = _validated_checkout(candidate, "committing checkout")
    if primary != bound_primary:
        raise EntryPointError(
            f"committing checkout ({checkout}, repository {primary}) "
            f"does not belong to bound product repository ({bound_primary})"
        )
    git_dir = _env_path("GIT_DIR", cwd)
    if git_dir is not None and git_dir != expected_git_dir:
        raise EntryPointError(
            f"GIT_DIR ({git_dir}) does not match committing checkout {checkout} ({expected_git_dir})"
        )
    git_common_dir = _env_path("GIT_COMMON_DIR", cwd)
    if git_common_dir is not None and git_common_dir != bound_primary / ".git":
        raise EntryPointError(
            f"GIT_COMMON_DIR ({git_common_dir}) does not match bound product repository ({bound_primary / '.git'})"
        )
    return checkout


def load_entry_point(hook_id: str, path: Path | None = None) -> EntryPoint:
    """Return the validated entry point for one hook id, or raise :class:`EntryPointError`.

    ``path`` defaults to ``ENTRY_POINTS_REL`` in the product checkout.
    """
    if path is None:
        path = _product_checkout() / ENTRY_POINTS_REL
    document = _fields(_read(path), _TOP_FIELDS, "entry-point file")
    if document["schema"] != SCHEMA or type(document["schema_version"]) is not int:
        raise EntryPointError(f"schema must be {SCHEMA!r} with an integer schema_version")
    if document["schema_version"] != SCHEMA_VERSION:
        raise EntryPointError(f"schema_version {document['schema_version']} is not {SCHEMA_VERSION}")
    if document["origin"] != ENTRY_POINTS_REL or path.name != Path(ENTRY_POINTS_REL).name:
        raise EntryPointError(f"origin and file name must be {ENTRY_POINTS_REL!r}")
    entries = document["entry_points"]
    if not isinstance(entries, dict):
        raise EntryPointError("entry_points must be an object")
    # Validate every entry, so a malformed sibling refuses the whole file.
    validated = {name: _entry_point(name, raw) for name, raw in entries.items()}
    if hook_id not in validated:
        raise EntryPointError(f"no entry point for hook {hook_id!r}")
    return validated[hook_id]


def _entry_point(hook_id: str, raw: Any) -> EntryPoint:
    entry = _fields(raw, _ENTRY_FIELDS, f"entry point {hook_id!r}")
    match = _ENTRY_POINT_RE.match(entry["entry_point"]) if isinstance(entry["entry_point"], str) else None
    if match is None:
        raise EntryPointError(f"entry point {hook_id!r} must be 'scripts.<module>:<function>'")
    argv = entry["argv"]
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        raise EntryPointError(f"argv for {hook_id!r} must be a list of strings")
    return EntryPoint(module=match[1], function=match[2], argv=tuple(argv))


def run_entry_point(hook_id: str) -> int:
    """Import and call the product entry point for ``hook_id``; return its exit code."""
    checkout = _product_checkout()
    entry = load_entry_point(hook_id)
    function: Callable[[list[str]], object] | None = getattr(
        load_configured_module(entry.module, product_root=checkout), entry.function, None
    )
    if not callable(function):
        raise EntryPointError(f"{entry.module} has no callable {entry.function!r}")
    with contextlib.chdir(checkout):
        result = function(list(entry.argv))
    if type(result) is not int:
        raise EntryPointError(f"{entry.module}:{entry.function} returned {type(result).__name__}, not an exit code")
    return result

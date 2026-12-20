"""Bind dispatcher schemas using the native adapters' checked parent reads.

The canonical packaged review schema is read from the installed release package
(never from a worktree copy). Caller-supplied schema files stay on the attempt
reader.
"""

import importlib.machinery
import os
import re
import site
import stat
from json import JSONDecodeError
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from lu_machinery.agent_runtime.adapters._output_schema import load_output_schema
from lu_machinery.agent_runtime.attempt_safe_read import AttemptReadError, safe_read_attempt_file
from lu_machinery.common import json_depth
from lu_machinery.dispatcher.store import digest
from lu_machinery.review import review_contract
from lu_machinery.review.review_contract import (
    SCHEMA_RELATIVE_PATH,
    is_packaged_review_schema,
    packaged_review_schema_bytes,
    schema_path,
)


def _isolated_site_paths() -> list[str]:
    """Search directories an isolated (``python -I``) supervisor inherits from ``site``."""
    roots: list[str] = []
    seen: set[str] = set()

    def add(entry: str) -> None:
        if entry and entry not in seen and os.path.isdir(entry):
            seen.add(entry)
            roots.append(entry)

    for site_dir in site.getsitepackages():
        add(site_dir)
        try:
            pth_names = sorted(name for name in os.listdir(site_dir) if name.endswith(".pth"))
        except OSError:
            continue
        for name in pth_names:
            pth_file = os.path.join(site_dir, name)
            try:
                with open(pth_file, encoding="utf-8", errors="surrogateescape") as handle:
                    for raw in handle:
                        line = raw.strip()
                        if not line or line.startswith("#") or line.startswith(("import ", "import\t")):
                            continue
                        target = line if os.path.isabs(line) else os.path.abspath(os.path.join(site_dir, line))
                        add(target)
            except OSError:
                continue
    return roots


def _installed_package_root() -> Path | None:
    """The ``lu_machinery`` package directory installed in this interpreter's isolated site paths."""
    spec = importlib.machinery.PathFinder.find_spec("lu_machinery", _isolated_site_paths())
    if spec is None or spec.origin is None or not spec.submodule_search_locations:
        return None
    for location in spec.submodule_search_locations:
        try:
            # The parent resolved, the package directory itself not: a linked package root stays a link, which
            # ``_read_packaged_under`` refuses.
            return Path(location).parent.resolve(strict=True) / Path(location).name
        except OSError:
            continue
    return None


def _shadowed_installed_package_root() -> Path | None:
    """The installed ``lu_machinery`` root when the running process imported a checkout copy instead.

    When ``python -m lu_machinery.dispatch`` runs without ``-P`` from a machinery worktree,
    ``sys.path[0]`` loads the worktree's ``lu_machinery`` while the ``-I`` supervisor loads the
    installed release from ``site-packages``. Return that installed root only when the running
    package is shadowed and ``review_contract._packaged_review_schema`` was not redirected to a
    test resource outside the loaded package.
    """
    installed = _installed_package_root()
    if installed is None:
        return None
    contract_file = getattr(review_contract, "__file__", None)
    if not isinstance(contract_file, str) or not contract_file:
        return None
    try:
        loaded_pkg = Path(contract_file).resolve(strict=True).parents[1]
    except (OSError, IndexError):
        return None
    if loaded_pkg == installed:
        return None
    resource = review_contract._packaged_review_schema()
    if isinstance(resource, Path):
        try:
            if not resource.resolve(strict=True).is_relative_to(loaded_pkg):
                return None
        except OSError:
            return None
    return installed


def _read_packaged_under(root: Path, relative_parts: tuple[str, ...]) -> tuple[Path, bytes]:
    """Read ``root / relative_parts`` following no symlink from the package root ``root`` down (uv hard links
    allowed); ``root``'s parents may be links, ``root`` itself may not."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)
    resolved_root = root.parent.resolve(strict=True) / root.name
    fd = os.open(resolved_root, dir_flags)
    try:
        for part in relative_parts[:-1]:
            child = os.open(part, dir_flags, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open(relative_parts[-1], file_flags, dir_fd=fd)
    finally:
        os.close(fd)
    try:
        if not stat.S_ISREG(os.fstat(leaf).st_mode):
            raise OSError("packaged review schema is not a regular file")
        with os.fdopen(leaf, "rb") as handle:
            leaf = -1
            payload = handle.read()
    finally:
        if leaf >= 0:
            os.close(leaf)
    return resolved_root.joinpath(*relative_parts), payload


_SYMLINK_REFUSAL = "review_output_schema_symlink: the packaged review schema path has a link at or below the package"


def _link_at_or_below(root: Path, parts: tuple[str, ...]) -> bool:
    """Whether the package directory ``root`` or a directory or file below it on the way to ``parts`` is a link."""
    return any(root.joinpath(*parts[:depth]).is_symlink() for depth in range(len(parts) + 1))


def _canonical_packaged(resource: Path) -> Path:
    """The resolved path of the packaged resource ``resource``: the package directory, then ``SCHEMA_RELATIVE_PATH``.
    A link above the package directory (a release runtime, such as a ``.venv`` that names its release directory, as a
    peer server imports it) is the install layout; a link at the package directory or below it is refused (#2325).
    An unresolvable path raises ``OSError``."""
    candidate = Path(os.path.abspath(resource))
    depth = len(SCHEMA_RELATIVE_PATH.split("/")) + 1  # the package directory and the parts below it
    # Read the links before resolving, so a linked package with a missing or dangling schema still says so.
    if _link_at_or_below(candidate.parents[depth - 2], candidate.parts[-(depth - 1):]):
        raise ValueError(_SYMLINK_REFUSAL)
    resolved = candidate.resolve(strict=True)
    if resolved != candidate.parents[depth - 1].resolve(strict=True).joinpath(*candidate.parts[-depth:]):
        raise ValueError(_SYMLINK_REFUSAL)
    return resolved


def _is_installed_review_schema(path: Path) -> bool:
    """Whether ``path`` is the installed release's packaged findings schema, by its resolved path."""
    try:
        candidate = Path(os.path.abspath(path))
        resolved = candidate.resolve(strict=True)
    except OSError:
        return False
    if resolved != candidate:
        return False
    shadowed = _shadowed_installed_package_root()
    if shadowed is not None:
        expected = shadowed.joinpath(*SCHEMA_RELATIVE_PATH.split("/"))
        try:
            return resolved == expected.resolve(strict=True) and expected == expected.resolve(strict=True)
        except OSError:
            return False
    resource = review_contract._packaged_review_schema()
    if not isinstance(resource, Path):
        return False
    try:
        resource_resolved = _canonical_packaged(resource)
    except (OSError, ValueError):
        return False
    return resolved == resource_resolved and is_packaged_review_schema(resolved)


def _read_installed_review_schema() -> tuple[Path, bytes]:
    """Return ``(canonical_path, bytes)`` of the installed release's packaged review schema."""
    shadowed = _shadowed_installed_package_root()
    if shadowed is not None:
        parts = tuple(SCHEMA_RELATIVE_PATH.split("/"))
        try:
            return _read_packaged_under(shadowed, parts)
        except OSError as exc:
            # The no-follow open refused a link (PR 2370 F2): say so, as the direct reader does.
            if _link_at_or_below(shadowed, parts):
                raise ValueError(_SYMLINK_REFUSAL) from exc
            raise ValueError(
                "review_output_schema_unavailable: installed packaged review schema is not a readable regular file"
            ) from exc
    resource = review_contract._packaged_review_schema()
    if not isinstance(resource, Path):
        raise ValueError("review_output_schema_unavailable: packaged review schema has no filesystem path")
    try:
        resolved = _canonical_packaged(resource)
    except OSError as exc:
        raise ValueError(
            "review_output_schema_unavailable: installed packaged review schema is not a readable regular file"
        ) from exc
    try:
        payload = packaged_review_schema_bytes()
    except OSError as exc:
        raise ValueError(
            "review_output_schema_unavailable: installed packaged review schema is not a readable regular file"
        ) from exc
    return resolved, payload


def _requires_packaged_review_schema(options) -> bool:
    """Whether ``options`` describes a code/infra ``--require-review-verdict`` dispatch."""
    if not isinstance(options, dict):
        return False
    if options.get("require_review_verdict") not in (True, "True"):
        return False
    profile = options.get("review_profile")
    return schema_path(profile=profile if isinstance(profile, str) else None, task=options) is not None


def _uses_packaged_schema(options) -> bool:
    if not isinstance(options, dict):
        return False
    path = options.get("output_schema_path")
    if not isinstance(path, str) or not Path(path).is_absolute():
        return False
    return _is_installed_review_schema(Path(path))


def _load_packaged_schema(options: dict) -> dict:
    """Validate the packaged findings schema without the attempt reader.

    The path is only the identity of that resource. The bytes, the digest and
    the schema check are the package resource. A refusal from any other file
    is not a reason to take this path.
    """
    path = options.get("output_schema_path")
    digest_hex = options.get("output_schema_sha256")
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError("output_schema_path must be a non-empty absolute path")
    if not isinstance(digest_hex, str) or re.fullmatch(r"[0-9a-f]{64}", digest_hex) is None:
        raise ValueError("output_schema_sha256 must be a lowercase SHA-256")
    if not _is_installed_review_schema(Path(path)):
        raise ValueError("output schema is not the packaged review schema")
    try:
        _installed_path, payload = _read_installed_review_schema()
    except ValueError as exc:
        raise ValueError("output schema is not a readable file") from exc
    if digest(payload) != digest_hex:
        raise ValueError("output schema SHA-256 changed after dispatch validation")
    schema = json_depth.loads(payload, max_depth=512)
    if not isinstance(schema, dict):
        raise ValueError("output schema JSON must be an object")
    Draft202012Validator.check_schema(schema)
    return schema


def provider_options(options: dict) -> dict:
    """Ask the inline schema loaders for the wire contract only during admission and launch."""
    return dict(options, change_report_transport="v1")


def load(options):
    schema = _load_payload(options)
    if schema is not None and options.get("change_report_transport") == "v1":
        from lu_machinery.dispatcher.change_report import transport

        return transport(schema)
    return schema


def _load_payload(options):
    try:
        if _requires_packaged_review_schema(options):
            if not _uses_packaged_schema(options):
                raise ValueError(
                    "review_output_schema_mismatch: --require-review-verdict binds only the installed packaged review schema"
                )
            return _load_packaged_schema(options)
        if _uses_packaged_schema(options):
            return _load_packaged_schema(options)
        return load_output_schema(options)
    except (AttemptReadError, SchemaError, UnicodeError, JSONDecodeError) as exc:
        raise ValueError("output schema is unsafe or invalid") from exc


def _resolve_candidate(raw_path: str, repo: Path) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = repo / candidate
        if not Path(os.path.abspath(candidate)).is_relative_to(repo.resolve()):
            raise ValueError("relative output schema must be inside the repository")
    candidate = Path(os.path.abspath(candidate))
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("output schema is not a readable file") from exc
    if resolved != candidate:
        raise ValueError("output schema path must not traverse symlinks")
    return candidate


def bind_review_schema(raw_path: str | None, repo: Path) -> dict[str, str]:
    """Bind the installed release's packaged review schema for ``--require-review-verdict``.

    When ``raw_path`` is omitted, always binds the installed release's packaged copy (even
    when the CLI was imported from a machinery worktree without ``-P``). When ``raw_path``
    is supplied, refuses any path other than that installed packaged schema with a typed reason.
    """
    installed_path, payload = _read_installed_review_schema()
    if raw_path is not None:
        candidate = _resolve_candidate(raw_path, repo)
        if candidate != installed_path:
            raise ValueError(
                "review_output_schema_mismatch: --require-review-verdict binds only the "
                "installed packaged review schema; omit --output-schema"
            )
    options = dict(
        output_schema_path=str(installed_path),
        output_schema_sha256=digest(payload),
        review_write_root=str(installed_path.parent),
    )
    load({**options, "require_review_verdict": "True"})
    return options


def bind(raw_path: str, repo: Path) -> dict[str, str]:
    candidate = _resolve_candidate(raw_path, repo)
    root = candidate.parent
    # Chosen before any read. A hard-linked caller file is not this resource,
    # and its attempt-reader refusal is final.
    if _is_installed_review_schema(candidate):
        try:
            _installed_path, payload = _read_installed_review_schema()
        except ValueError as exc:
            raise ValueError("output schema is not a readable file") from exc
    else:
        try:
            payload = safe_read_attempt_file(candidate, trusted_root=root)
        except AttemptReadError as exc:
            raise ValueError("output schema is not a readable regular file") from exc
    options = dict(output_schema_path=str(candidate), output_schema_sha256=digest(payload), review_write_root=str(root))
    load(options)
    return options

"""Runtime configuration override loader, deep-merger, and trust checks.

Resolves an operator-owned settings directory outside the installed package:

1. Explicit ``LU_CONFIG_DIR`` environment override (must exist and pass trust checks;
   never falls back when set).
2. Optional ``config_dir`` field from ``machinery.host.v1`` (``host_context``).
3. Default ``<host-context-dir>/config`` (``/etc/machinery/config``), applied only
   when present; when absent, packaged defaults in ``lu_machinery/config/`` apply
   unchanged.

Files in the override directory deep-merge over (or, with ``merge_mode: replace``
or for text/TSV files, replace) the matching packaged file in
``lu_machinery/config/``. Every read checks the filesystem fresh so operational
edits take effect immediately with no rebuild, release, or restart.
"""

from __future__ import annotations

import copy
import errno
import json
import logging
import math
import os
import stat
import threading
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from lu_machinery import host_context
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path

CONFIG_DIR_ENV = "LU_CONFIG_DIR"
DEFAULT_CONFIG_DIR_NAME = "config"
DEFAULT_CONFIG_DIR = host_context.DEFAULT_PATH.parent / DEFAULT_CONFIG_DIR_NAME


def _default_config_dir() -> Path:
    """Resolve the default config directory dynamically from ``host_context.DEFAULT_PATH``."""
    return host_context.DEFAULT_PATH.parent / DEFAULT_CONFIG_DIR_NAME
MAX_OVERRIDE_BYTES = 256 * 1024
MAX_DEPTH = 32
MERGE_MODE_KEY = "merge_mode"
VALID_MERGE_MODES = frozenset({"merge", "replace"})
# Files inside lu_machinery/config/ that are build/lint metadata or templates, not runtime configs.
EXCLUDED_PACKAGED_FILES = frozenset({"package_boundary.yaml", "retention-plan.plist.example"})
PACKAGED_SOURCE = "packaged"

# These are supported package artifacts, but no runtime setting can supersede
# a reviewed blob, a repository-specific policy, or an explicit input.
NON_LIVE_CONFIGS = {
    "backup-allowlist.json": "backup facts are verified against the Git index",
    "code_owners.yaml": "review ownership is pinned to the merge base or trusted package",
    "health_round.yaml": "the daily report follows the reviewed settings in the installed package",
    "job_routing.yaml": "shadow comparisons use the approved table in the installed package",
    "no_admin_repositories.json": "sudo restrictions follow the reviewed list in the installed package",
    "npm-audit-ignore.yaml": "npm audit uses repository policy or an explicit ignore file",
    "path_grants.yaml": "automatic path grants follow the reviewed rule in the installed package",
    "pip-audit-ignore.yaml": "pip audit uses repository policy or an explicit ignore file",
    "red-ci-known-failures.yaml": "red CI lookup requires an explicit registry",
    "reliability_checklist.yaml": "review checklist is pinned to the merge base or trusted package",
    "review_size_budget.yaml": "pull request CI reads the budget of the base commit",
    "tool_readiness.yaml": "canary dispatch settings are pinned to the installed package",
}

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

SchemaValidator = Callable[[Any, str | Path], None]


class ConfigLayerError(ValueError):
    """Base error for runtime configuration override resolution, trust, or validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ConfigTrustError(ConfigLayerError):
    """Raised when an override directory or file fails path, ownership, or permission checks."""


class ConfigOverrideError(ConfigLayerError):
    """Raised when an override file or merged result is malformed; always names file and key."""

    def __init__(
        self,
        file_path: Path | str,
        key_path: str,
        message: str,
        *,
        code: str = "invalid_config_override",
    ) -> None:
        self.file_path = str(file_path)
        self.key_path = key_path or "<root>"
        self.detail = message
        super().__init__(code, f"{self.file_path} [{self.key_path}]: {message}")


@dataclass(frozen=True)
class ConfigResolution:
    """Resolved effective configuration with per-key provenance."""

    name: str
    packaged_path: Path
    override_path: Path | None
    data: Any
    sources: Mapping[str, str]
    merge_mode: str
    retained: bool = False


_STRICT_YAML_LOADERS: dict[type[Any], type[Any]] = {}
# PyYAML's SafeConstructor also raises native exceptions for malformed scalars
# (e.g. impossible dates, empty tagged integers and unknown tagged booleans).
_YAML_SCALAR_ERRORS = (ValueError, OverflowError, LookupError, AttributeError)


def _safe_yaml_base_loader() -> type[Any]:
    """Return ``yaml.CSafeLoader`` when libyaml is available, else ``yaml.SafeLoader``."""
    import yaml

    c_loader: object = getattr(yaml, "CSafeLoader", None)
    if isinstance(c_loader, type) and issubclass(c_loader, yaml.constructor.SafeConstructor):
        return c_loader
    fallback: type[Any] = yaml.SafeLoader
    return fallback


def _get_strict_yaml_loader() -> type[Any]:
    """Build and cache the strict YAML SafeLoader lazily so JSON-only callers stay stdlib-only.

    Uses ``yaml.CSafeLoader`` when available and falls back to ``yaml.SafeLoader`` otherwise,
    with identical duplicate-key and scalar-error enforcement on both.
    """
    base_loader = _safe_yaml_base_loader()
    cached = _STRICT_YAML_LOADERS.get(base_loader)
    if cached is not None:
        return cached
    import yaml

    class _StrictSafeLoader(base_loader):  # type: ignore[valid-type, misc]
        """YAML SafeLoader that refuses duplicate mapping keys."""

        def construct_sequence(self, node: yaml.SequenceNode, deep: bool = False) -> list[Any]:
            # SafeLoader defers sequence items until after the enclosing
            # mapping returns, so a scalar failure needs its own location.
            try:
                items: list[Any] = super().construct_sequence(node, deep=deep)
                return items
            except _YAML_SCALAR_ERRORS as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a sequence", node.start_mark, str(exc), node.start_mark,
                ) from None

    def _construct_unique_mapping(
        loader: Any,
        node: yaml.MappingNode,
        deep: bool = False,
    ) -> dict[Any, Any]:
        loader.flatten_mapping(node)
        result: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in result:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"duplicate key {key!r}",
                    key_node.start_mark,
                )
            try:
                result[key] = loader.construct_object(value_node, deep=deep)
            except _YAML_SCALAR_ERRORS as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping", node.start_mark,
                    f"invalid YAML value for {key!r}: {exc}", value_node.start_mark,
                ) from None
        return result

    _StrictSafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        _construct_unique_mapping,
    )
    return _STRICT_YAML_LOADERS.setdefault(base_loader, _StrictSafeLoader)


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"non-finite JSON number {token!r}")


def _validate_filename(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in name)
    ):
        raise ConfigTrustError("invalid_config_name", f"config filename must be a clean basename, got {name!r}")
    return name


def _validate_dir_string(raw: str, source: str) -> Path:
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or "\x00" in raw
        or "\\" in raw
        or any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in raw)
    ):
        raise ConfigTrustError("invalid_config_dir", f"{source} must be a clean single-line path")
    path = Path(raw)
    if not path.is_absolute() or path.anchor != "/" or ".." in path.parts or path.as_posix() != raw:
        raise ConfigTrustError("invalid_config_dir", f"{source} must be an absolute normalized path")
    return path


def _assert_outside_git(path: Path, label: str) -> None:
    for ancestor in (path, *path.parents):
        try:
            (ancestor / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise ConfigTrustError("unreadable_config_dir", f"cannot inspect ancestors of {label}") from None
        raise ConfigTrustError("config_dir_in_git", f"{label} must live outside every Git work tree")


def _check_directory_trust(
    directory: Path,
    *,
    allow_current_user: bool,
    check_ancestors: bool,
    label: str,
) -> int:
    """Open ``directory`` safely and verify ownership, permissions, and non-Git placement.

    Returns an open ``O_DIRECTORY | O_NOFOLLOW`` file descriptor owned by the caller.
    """
    _assert_outside_git(directory, label)
    try:
        resolved = directory.resolve(strict=True)
    except FileNotFoundError:
        raise ConfigTrustError("missing_config_dir", f"{label} does not exist") from None
    except (OSError, RuntimeError):
        raise ConfigTrustError("unreadable_config_dir", f"{label} cannot be resolved") from None
    if resolved != directory:
        raise ConfigTrustError("symlink_config_dir", f"{label} must be a physical directory without symlinks")
    if check_ancestors:
        for parent in directory.parents:
            try:
                pstat = parent.lstat()
            except OSError:
                raise ConfigTrustError("untrusted_config_dir", f"cannot inspect parent of {label}") from None
            if not stat.S_ISDIR(pstat.st_mode) or pstat.st_uid != 0 or (pstat.st_mode & 0o022):
                raise ConfigTrustError(
                    "untrusted_config_dir",
                    f"{label} requires protected root-owned ancestor directories",
                )
    try:
        dir_fd = os.open(directory, _DIR_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ConfigTrustError("symlink_config_dir", f"{label} is a symlink or not a directory") from None
        raise ConfigTrustError("unreadable_config_dir", f"{label} cannot be opened") from None
    try:
        info = os.fstat(dir_fd)
        owners = {0, os.geteuid()} if allow_current_user else {0}
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or (info.st_mode & 0o022):
            raise ConfigTrustError(
                "untrusted_config_dir",
                f"{label} must be owned by an authorized operator and not group- or world-writable",
            )
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def resolve_override_dir(
    *,
    override_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path | None, bool]:
    """Return ``(directory, allow_current_user)`` for active runtime overrides, or ``(None, False)``.

    Resolution order:
    1. Explicit ``override_dir`` argument (treated as an explicit override; must exist).
    2. ``LU_CONFIG_DIR`` env variable when non-empty (must exist).
    3. ``host_context.HostContext.config_dir`` when configured in ``machinery.host.v1``.
    4. ``DEFAULT_CONFIG_DIR`` (``/etc/machinery/config``) when it exists on disk; if absent,
       returns ``(None, False)`` so hosts without overrides keep packaged defaults unchanged.
    """
    environ = os.environ if env is None else env
    if override_dir is not None:
        return _validate_dir_string(os.fspath(override_dir), "override_dir"), True

    raw_env = environ.get(CONFIG_DIR_ENV, "")
    if raw_env:
        return _validate_dir_string(raw_env, CONFIG_DIR_ENV), True

    try:
        cfg_dir, allow_user = host_context.load_config_dir(env=environ)
    except host_context.HostContextError as exc:
        # Do not mask invalid or untrusted host context bindings.
        raise ConfigTrustError("invalid_host_context", f"cannot load host context: {exc}") from None
    if cfg_dir is not None:
        return _validate_dir_string(os.fspath(cfg_dir), "host_context.config_dir"), allow_user

    default_dir = _default_config_dir()
    if os.path.lexists(default_dir):
        return default_dir, False
    return None, False


def protected_override_dir(*, env: Mapping[str, str] | None = None) -> Path | None:
    """The configured override directory path when present, for write-boundary protection.

    Unlike :func:`resolve_override_dir`, returns the path even if trust checks have not run yet,
    and returns ``None`` only when no override directory is configured or present.
    """
    environ = os.environ if env is None else env
    raw_env = environ.get(CONFIG_DIR_ENV, "")
    if raw_env:
        return _validate_dir_string(raw_env, CONFIG_DIR_ENV)
    cfg_dir, _ = host_context.load_config_dir(env=environ)
    if cfg_dir is not None:
        return _validate_dir_string(os.fspath(cfg_dir), "host_context.config_dir")
    default_dir = _default_config_dir()
    if os.path.lexists(default_dir):
        return default_dir
    return None


def _read_file_below(
    dir_fd: int,
    directory: Path,
    name: str,
    *,
    allow_current_user: bool,
) -> bytes | None:
    """Read regular file ``name`` below ``dir_fd`` with ``O_NOFOLLOW`` and trust checks."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfigTrustError("symlink_override_file", f"{directory / name} must not be a symlink") from None
        raise ConfigTrustError("unreadable_override_file", f"{directory / name} cannot be opened: {exc.strerror}") from None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            owners = {0, os.geteuid()} if allow_current_user else {0}
            if not stat.S_ISREG(info.st_mode):
                raise ConfigTrustError("non_regular_override_file", f"{directory / name} must be a regular file")
            if info.st_uid not in owners or (info.st_mode & 0o022):
                raise ConfigTrustError(
                    "untrusted_override_file",
                    f"{directory / name} must be owned by an authorized operator and not group- or world-writable",
                )
            if info.st_size > MAX_OVERRIDE_BYTES:
                raise ConfigOverrideError(
                    directory / name,
                    "<root>",
                    f"override file exceeds maximum size of {MAX_OVERRIDE_BYTES} bytes",
                )
            data = handle.read(MAX_OVERRIDE_BYTES + 1)
    except ConfigLayerError:
        raise
    except OSError as exc:
        raise ConfigTrustError("unreadable_override_file", f"{directory / name} cannot be read: {exc.strerror}") from None
    if len(data) > MAX_OVERRIDE_BYTES:
        raise ConfigOverrideError(
            directory / name,
            "<root>",
            f"override file exceeds maximum size of {MAX_OVERRIDE_BYTES} bytes",
        )
    return data


def default_override_files() -> tuple[Path, tuple[tuple[str, bytes], ...]] | None:
    """Read root-owned files in the host config override dir for read-only sandbox projection.

    Reads optional ``config_dir`` from the root-owned default host binding when present,
    falling back to ``DEFAULT_CONFIG_DIR``. Used by ``agy_sandbox._host_projections`` so an
    unprivileged user namespace can mount root-owned override files read-only as the user's own
    files (matching ``host_context.default_binding_bytes``). Returns ``None`` when the directory
    does not exist.
    """
    target_dir = _default_config_dir()
    try:
        binding = host_context.default_binding_bytes()
    except host_context.HostContextError as exc:
        raise ConfigTrustError("invalid_host_context", f"cannot inspect default host binding: {exc}") from None
    if binding is not None:
        raw_binding = host_context._decode(binding)
        if isinstance(raw_binding, dict) and "config_dir" in raw_binding:
            target_dir = _validate_dir_string(raw_binding["config_dir"], "host_context.config_dir")
    if target_dir == host_context.DEFAULT_PATH or host_context.DEFAULT_PATH.is_relative_to(target_dir):
        raise ConfigTrustError("invalid_config_dir", "config override directory must not contain the host binding file")
    if not os.path.lexists(target_dir):
        return None
    dir_fd = _check_directory_trust(
        target_dir,
        allow_current_user=False,
        check_ancestors=True,
        label=str(target_dir),
    )
    try:
        entries: list[tuple[str, bytes]] = []
        for entry_name in sorted(os.listdir(dir_fd)):
            if entry_name.startswith("."):
                continue
            _validate_filename(entry_name)
            raw = _read_file_below(dir_fd, target_dir, entry_name, allow_current_user=False)
            if raw is not None:
                entries.append((entry_name, raw))
        return target_dir, tuple(entries)
    finally:
        os.close(dir_fd)


def _check_depth_and_finiteness(value: Any, file_path: Path | str, key_path: str = "", depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ConfigOverrideError(file_path, key_path, f"nesting depth exceeds limit ({MAX_DEPTH})")
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigOverrideError(file_path, key_path, f"non-finite float value {value!r} is not allowed")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ConfigOverrideError(
                    file_path,
                    f"{key_path}.{k}" if key_path else str(k),
                    f"mapping key must be a string, got {type(k).__name__}",
                )
            child_path = f"{key_path}.{k}" if key_path else k
            _check_depth_and_finiteness(v, file_path, child_path, depth + 1)
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            child_path = f"{key_path}[{idx}]" if key_path else f"[{idx}]"
            _check_depth_and_finiteness(item, file_path, child_path, depth + 1)


def _parse_structured(raw: bytes, path: Path) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigOverrideError(path, "<root>", f"file is not valid UTF-8: {exc}") from None
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            data = json_depth.loads(
                text,
                max_depth=MAX_DEPTH,
                object_pairs_hook=_unique_json_pairs,
                parse_constant=_reject_non_finite,
            )
        except (ValueError, RecursionError) as exc:
            raise ConfigOverrideError(path, "<root>", f"invalid JSON: {exc}") from None
    elif suffix in {".yaml", ".yml"}:
        import yaml

        try:
            data = yaml.load(text, Loader=_get_strict_yaml_loader())  # nosec B506 — SafeLoader subclass
        except (yaml.YAMLError, TypeError, RecursionError, *_YAML_SCALAR_ERRORS) as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f"line:{mark.line + 1}" if mark is not None else "<root>"
            raise ConfigOverrideError(path, where, f"invalid YAML: {exc}") from None
    else:
        return text
    _check_depth_and_finiteness(data, path)
    return data


def _record_leaf_sources(value: Any, source: str, out: dict[str, str], prefix: str = "") -> None:
    if isinstance(value, dict) and value:
        for k, v in value.items():
            child = f"{prefix}.{k}" if prefix else str(k)
            _record_leaf_sources(v, source, out, child)
    else:
        out[prefix or "<root>"] = source


def _deep_merge(
    base: dict[str, Any],
    override: dict[str, Any],
    *,
    override_source: str,
    sources: dict[str, str],
    prefix: str = "",
) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(base)
    for key, ov_val in override.items():
        dotted = f"{prefix}.{key}" if prefix else key
        base_val = merged.get(key)
        if isinstance(base_val, dict) and isinstance(ov_val, dict):
            merged[key] = _deep_merge(
                base_val,
                ov_val,
                override_source=override_source,
                sources=sources,
                prefix=dotted,
            )
        else:
            # Remove stale child provenance if a dict was replaced by a scalar/list.
            if isinstance(base_val, dict):
                stale_prefix = dotted + "."
                for existing_key in [k for k in sources if k == dotted or k.startswith(stale_prefix)]:
                    del sources[existing_key]
            merged[key] = copy.deepcopy(ov_val)
            _record_leaf_sources(merged[key], override_source, sources, dotted)
    return merged


def list_packaged_configs() -> tuple[str, ...]:
    """Return sorted basenames of all runtime config files in ``lu_machinery/config/``."""
    cfg_dir = machinery_path("config")
    names = [
        entry.name
        for entry in sorted(cfg_dir.iterdir(), key=lambda p: p.name)
        if entry.is_file() and entry.name not in EXCLUDED_PACKAGED_FILES and not entry.name.startswith(".")
    ]
    return tuple(names)


def packaged_config_path(name: str) -> Path:
    """Return the verified packaged path for ``name`` inside ``lu_machinery/config/``."""
    safe_name = _validate_filename(name)
    path = machinery_path(f"config/{safe_name}")
    if not path.is_file():
        raise FileNotFoundError(f"packaged config file does not exist: config/{safe_name}")
    return path


def _stat_sig(path: Path) -> tuple[bool, int, int, int, int, int, int, int]:
    try:
        st = path.lstat()
    except OSError:
        return (False, 0, 0, 0, 0, 0, 0, 0)
    return (True, st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def config_cache_key(
    name: str,
    *,
    base_path: Path | None = None,
    override_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Any, ...]:
    """Return a stat-validated cache key for ``name`` across packaged and override files.

    Captures device, inode, mode, uid, size, mtime_ns, and ctime_ns for the packaged file,
    the resolved override directory, and the override file so edits, replacements, permission
    changes, and removals invalidate any in-process cache without a restart. Raises
    :class:`ConfigTrustError` if the configured override directory string or host context is
    invalid.
    """
    safe_name = _validate_filename(name)
    packaged = packaged_config_path(safe_name) if base_path is None else Path(base_path)
    resolved_dir, allow_user = resolve_override_dir(override_dir=override_dir, env=env)
    return (
        str(packaged),
        _stat_sig(packaged),
        str(resolved_dir) if resolved_dir is not None else None,
        allow_user,
        _stat_sig(resolved_dir) if resolved_dir is not None else None,
        _stat_sig(resolved_dir / safe_name) if resolved_dir is not None else None,
    )


def load_packaged_config(name: str) -> ConfigResolution:
    """Validate an installed compatibility contract without consulting the host's runtime overrides."""
    path = packaged_config_path(name)
    return _resolve(name, path, path.read_bytes(), None, None)


def load_config(
    name: str,
    *,
    base_path: Path | None = None,
    override_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    validator: SchemaValidator | None = None,
    apply_registered_schema: bool = True,
) -> ConfigResolution:
    """Load packaged config ``name``, merge any runtime override, and validate the result.

    Raises :class:`ConfigOverrideError` (naming file and key) on any malformed override or
    schema failure, and :class:`ConfigTrustError` on any untrusted override directory/file.
    """
    safe_name = _validate_filename(name)
    packaged = packaged_config_path(safe_name) if base_path is None else Path(base_path)
    base_bytes = packaged.read_bytes()
    directory, allow_user = resolve_override_dir(override_dir=override_dir, env=env)
    with _override_directory(directory, allow_user) as fd:
        raw = _read_file_below(fd, directory, safe_name, allow_current_user=allow_user) if fd is not None and directory else None
    return _resolve(
        safe_name, packaged, base_bytes, directory, raw,
        base_source=PACKAGED_SOURCE if base_path is None else f"base:{packaged.name}",
        validator=validator, apply_registered_schema=apply_registered_schema,
    )


@contextmanager
def _override_directory(directory: Path | None, allow_user: bool) -> Iterator[int | None]:
    if directory is None:
        yield None
        return
    fd = _check_directory_trust(
        directory, allow_current_user=allow_user, check_ancestors=not allow_user, label=str(directory),
    )
    try:
        yield fd
    finally:
        os.close(fd)


def _resolve(
    safe_name: str,
    packaged: Path,
    base_bytes: bytes,
    directory: Path | None,
    override_bytes: bytes | None,
    *,
    base_source: str = PACKAGED_SOURCE,
    validator: SchemaValidator | None = None,
    apply_registered_schema: bool = True,
) -> ConfigResolution:
    base_data = _parse_structured(base_bytes, packaged)
    sources: dict[str, str] = {}
    _record_leaf_sources(base_data, base_source, sources)
    override_path = directory / safe_name if directory is not None and override_bytes is not None else None
    merged_data: Any = base_data
    merge_mode = "packaged"
    if override_bytes is not None and override_path is not None:
        override_source = f"override:{override_path.name}"
        if packaged.suffix.lower() in {".yaml", ".yml", ".json"}:
            override_data = _parse_structured(override_bytes, override_path)
            if override_data is None:
                raise ConfigOverrideError(
                    override_path,
                    "<root>",
                    "override file is empty; remove the file instead of leaving it blank",
                )
            if isinstance(base_data, dict):
                if not isinstance(override_data, dict):
                    raise ConfigOverrideError(
                        override_path,
                        "<root>",
                        f"expected a mapping to merge over {safe_name}, got {type(override_data).__name__}",
                    )
                override_copy = dict(override_data)
                raw_mode = override_copy.pop(MERGE_MODE_KEY, "merge")
                if not isinstance(raw_mode, str) or raw_mode not in VALID_MERGE_MODES:
                    raise ConfigOverrideError(
                        override_path,
                        MERGE_MODE_KEY,
                        f"merge_mode must be one of {sorted(VALID_MERGE_MODES)}, got {raw_mode!r}",
                    )
                merge_mode = raw_mode
                if merge_mode == "replace":
                    merged_data = copy.deepcopy(override_copy)
                    sources = {}
                    _record_leaf_sources(merged_data, override_source, sources)
                else:
                    merged_data = _deep_merge(
                        base_data,
                        override_copy,
                        override_source=override_source,
                        sources=sources,
                    )
            else:
                merge_mode = "replace"
                merged_data = override_data
                sources = {}
                _record_leaf_sources(merged_data, override_source, sources)
        else:
            try:
                merged_data = override_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ConfigOverrideError(override_path, "<root>", f"file is not valid UTF-8: {exc}") from None
            merge_mode = "replace"
            sources = {"<root>": override_source}

    report_path: Path = override_path if override_path is not None else packaged
    if apply_registered_schema:
        from lu_machinery.config_layer.schemas import validate_config

        if safe_name == "model_catalog.yaml" and override_path is not None and merge_mode == "merge":
            from lu_machinery.review.model_catalog import narrow_overridden_ukrainian_seats

            narrow_overridden_ukrainian_seats(
                merged_data, base_data, sources, f"override:{override_path.name}",
                lambda restored: validate_config(safe_name, restored, report_path),
            )
        validate_config(safe_name, merged_data, report_path)
    if override_path is not None:
        if safe_name in NON_LIVE_CONFIGS:
            raise ConfigOverrideError(override_path, "<root>", NON_LIVE_CONFIGS[safe_name], code="not_live_settable")
        from lu_machinery.config_layer.schemas import validate_override_authority

        validate_override_authority(safe_name, base_data, merged_data, override_path)
    if validator is not None:
        validator(merged_data, report_path)

    return ConfigResolution(
        name=safe_name,
        packaged_path=packaged,
        override_path=override_path,
        data=merged_data,
        sources=MappingProxyType(sources),
        merge_mode=merge_mode,
    )


@dataclass(frozen=True)
class _RuntimeSnapshot:
    authority: tuple[Path, bytes, Path | None, bool, tuple[int, int] | None]
    override: bytes | None
    resolution: ConfigResolution


# Only the latest validated document per packaged file. Never cache trust:
# re-open via the checked descriptor on every decision, including cache hits.
_RUNTIME: dict[str, _RuntimeSnapshot] = {}
_RUNTIME_LOCK = threading.RLock()


def _runtime_resolution(
    path: Path, base: bytes, *, env: Mapping[str, str] | None = None,
) -> ConfigResolution:
    name = path.name
    directory, allow_user = resolve_override_dir(env=env)
    with _RUNTIME_LOCK, _override_directory(directory, allow_user) as fd:
        info = os.fstat(fd) if fd is not None else None
        authority = (path, base, directory, allow_user, (info.st_dev, info.st_ino) if info else None)
        prior = _RUNTIME.get(name)
        if prior is not None and prior.authority != authority:
            prior = None
        try:
            raw = (
                _read_file_below(fd, directory, name, allow_current_user=allow_user)
                if fd is not None and directory else None
            )
            if prior is not None and raw == prior.override:
                return prior.resolution
            result = _resolve(name, path, base, directory, raw)
        except ConfigOverrideError as exc:
            # Inspection (load_config, check, show) always reports the actual
            # failure. Runtime decisions can retain only a previously validated
            # value from this exact base and binding. Trust errors propagate.
            logging.getLogger(__name__).error("Rejected %s [%s]", name, exc.key_path)
            if prior is None:
                raise
            return replace(prior.resolution, retained=True)
        _RUNTIME[name] = _RuntimeSnapshot(authority, raw, result)
        return result


def load_runtime_config(name: str, *, env: Mapping[str, str] | None = None) -> ConfigResolution:
    """Return an independent copy of the last validated decision input, with provenance."""
    path = packaged_config_path(name)
    result = _runtime_resolution(path, path.read_bytes(), env=env)
    return replace(result, data=copy.deepcopy(result.data))


def clear_runtime_cache(name: str) -> None:
    with _RUNTIME_LOCK:
        _RUNTIME.pop(name, None)


def is_packaged_config(path: Path) -> bool:
    """Explicit files and profile registries keep their own validation and authority."""
    return path.parent == machinery_path("config")


def read_runtime_yaml(path: Path, *, owner_section: str | None = None) -> Any:
    """Read a packaged operating setting, or the caller's independent YAML document."""
    if is_packaged_config(path):
        base = path.read_bytes()
        try:
            return copy.deepcopy(_runtime_resolution(path, base).data)
        except ConfigOverrideError as exc:
            # A documentation package can ship just an owner index. Only
            # that consumer accepts a single-section base. An override must
            # always validate as a complete operating registry.
            if owner_section is not None and exc.file_path == str(path):
                index = _parse_structured(base, path)
                if isinstance(index, dict) and index.keys() == {owner_section}:
                    return index
            raise
    import yaml

    text = path.read_text(encoding="utf-8")
    if getattr(yaml, "CSafeLoader", None) is not None:
        return yaml.load(text, Loader=yaml.CSafeLoader)
    return yaml.safe_load(text)


def runtime_config_bytes(path: Path, base: bytes | None = None) -> bytes:
    """Keep exact base bytes unless a validated overlay changes this packaged input.

    Byte-based parsers, content caches and evidence digests must all see the same
    effective document. JSON is also a valid input to the fleet YAML readers.
    """
    if base is None:
        base = path.read_bytes()
    if not is_packaged_config(path):
        return base
    result = _runtime_resolution(path, base)
    if result.override_path is None:
        return base
    if isinstance(result.data, str):
        return result.data.encode("utf-8")
    return json.dumps(result.data, ensure_ascii=False, allow_nan=False).encode("utf-8")


def load_config_data(
    name: str,
    *,
    base_path: Path | None = None,
    override_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    validator: SchemaValidator | None = None,
) -> Any:
    """Read live defaults for decisions. Explicit inspection and custom validation stay strict."""
    if base_path is None and override_dir is None and validator is None:
        return load_runtime_config(name, env=env).data
    return load_config(
        name,
        base_path=base_path,
        override_dir=override_dir,
        env=env,
        validator=validator,
    ).data


def flatten_effective_values(data: Any, sources: Mapping[str, str], prefix: str = "") -> list[dict[str, Any]]:
    """Return sorted ``[{key, value, source}]`` rows for CLI inspection."""
    rows: list[dict[str, Any]] = []
    if isinstance(data, dict) and data:
        for key in sorted(data):
            child = f"{prefix}.{key}" if prefix else str(key)
            rows.extend(flatten_effective_values(data[key], sources, child))
    else:
        leaf = prefix or "<root>"
        rows.append({"key": leaf, "value": data, "source": sources.get(leaf, PACKAGED_SOURCE)})
    return rows

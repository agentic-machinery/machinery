"""Load and validate the single machinery.host.v1 host binding.

The default file is root-owned. LU_HOST_CONTEXT can select a trusted scratch
file for tests and canaries, or a state projection from the sandbox launcher.
The projection contains the state directory and an optional opaque host ID.
The state role requires no Git or private mounts. The wheel digest records the
intended artifact for the installer. The startup probe checks the installed
distribution version and its import.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from lu_machinery.api.occupancy_sanitize import opaque_host_id
from lu_machinery.common import json_depth
from lu_machinery.state_paths import batch_state_dir

SCHEMA = "machinery.host.v1"
_SANDBOX_STATE_SCHEMA = "machinery.sandbox-state.v1"
DEFAULT_PATH = Path("/etc/machinery/host.v1.json")
CONTEXT_ENV = "LU_HOST_CONTEXT"
# Keep the wire names so a new bootstrap can re-enter a pre-upgrade Codex worker.
_HOOK_CONTEXT = "LU_CODEX_HOOK_CONTEXT"
_HOOK_DIGEST = "LU_CODEX_HOOK_CONTEXT_SHA256"
_HOOK_ORIGIN = "LU_WORKER_HOOK_ORIGINAL_CONTEXT"
REGISTRY_PATH = Path(__file__).with_name("config") / "fleet_repos.yaml"
_MAX_BYTES = 64 * 1024
_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
_DIGEST = re.compile(r"[a-fA-F0-9]{64}")
_SAFE_REPO_CONFIG = re.compile(
    rb"core\.(bare|filemode|ignorecase|logallrefupdates|precomposeunicode|repositoryformatversion|"
    rb"sparsecheckout|sparsecheckoutcone|symlinks)|"
    rb"extensions\.(objectformat|refstorage|worktreeconfig)|"
    rb"remote\.origin\.(fetch|partialclonefilter|promisor)|branch\..+\.merge|user\.(email|name)|"
    # T3 Code writes these three for each working copy, and gh reads the last one. They only name the branch
    # that a comparison or a pull request starts from: no program, no address, no hook and no file.
    rb"branch\..+\.(t3-merge-base|t3-merge-base-ref|gh-merge-base)|"
    rb"gc\.auto|maintenance\.(auto|strategy)|pack\.(deltacachesize|threads|windowmemory)|"
    rb"lfs\.(repositoryformatversion|https://github\.com/[\w.-]+/[\w.-]+/info/lfs\.access)"
)
_REMOTE_SELECTION_KEYS = re.compile(rb"(remote\.pushdefault|branch\..+\.(pushremote|remote))")


class HostContextError(ValueError):
    """A refusal with a stable code and a diagnostic free of host-specific values."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Runtime:
    python: Path
    lu_machinery: str
    wheel_sha256: str
    # Only a worker projection carries the original, unresolved hook entry.
    registration_python: Path | None = None


@dataclass(frozen=True)
class Product:
    repo: str
    python: Path


@dataclass(frozen=True)
class PrivateTool:
    path: Path
    sha256: str


@dataclass(frozen=True)
class CTO:
    workspace: Path
    starter: Path
    config_dir: Path
    lane_pause_file: Path | None = None


@dataclass(frozen=True)
class HostContext:
    state_root: Path
    runtime: Runtime
    repos: Mapping[str, Path]
    products: Mapping[str, Product]
    default_product: str
    private_tools: Mapping[str, PrivateTool]
    cto: CTO
    selector_file: Path
    monitor_url: str
    host: str | None = None
    host_id: str | None = None
    config_dir: Path | None = None


@dataclass(frozen=True)
class SandboxStateContext:
    state_root: Path
    path: Path
    host_id: str | None = None
    config_dir: Path | None = None


def _text(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value)
    ):
        raise HostContextError("invalid_schema", f"{field} must be a nonempty single-line string")
    return value


def _path(value: Any, field: str) -> Path:
    text = _text(value, field)
    path = Path(text)
    if not path.is_absolute() or path.anchor != "/" or ".." in path.parts or path.as_posix() != text:
        raise HostContextError("invalid_schema", f"{field} must be an absolute normalized path")
    return path


def _digest(value: Any, field: str) -> str:
    digest = _text(value, field)
    if not _DIGEST.fullmatch(digest):
        raise HostContextError("invalid_schema", f"{field} must be a SHA-256 hex digest")
    return digest.lower()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise HostContextError("invalid_schema", "context contains a duplicate JSON key")
        result[key] = value
    return result


def _object(value: Any, field: str, fields: str = "") -> dict[str, Any]:
    """Full v1 bindings may add fields during a run. Consume only the fields this reader knows."""
    if not isinstance(value, dict):
        raise HostContextError("invalid_schema", f"{field} must be an object")
    if not set(fields.split()) <= value.keys():
        raise HostContextError("invalid_schema", f"{field} has missing fields")
    if any(not _KEY.fullmatch(key) for key in value):
        raise HostContextError("invalid_schema", f"{field} has an invalid key")
    return value


def _monitor_url(value: Any) -> str:
    url = _text(value, "monitor_url")
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/"}
            and not (parsed.query or parsed.fragment)
            and (parsed.port is None or parsed.port > 0)
            and not any(char.isspace() or char in "\\?#" for char in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise HostContextError("invalid_schema", "monitor_url must be an HTTP(S) base URL without credentials")
    return url


def _optional_host_id(row: Mapping[str, Any]) -> str | None:
    if "host_id" not in row:
        return None
    value = row["host_id"]
    if not isinstance(value, str) or value in {"local", "unknown"} or not opaque_host_id(value):
        raise HostContextError("invalid_schema", "host_id must be an opaque server ID")
    return value


def _read(source: Path, env: Mapping[str, str], *, override: bool) -> Any:
    content = _read_bytes(source, override=override)
    # Scratch remains writable after admission. Each reader must verify the bytes it decodes.
    if (
        override and env.get(_HOOK_CONTEXT) == str(source)
        and hashlib.sha256(content).hexdigest() != env.get(_HOOK_DIGEST)
    ):
        raise HostContextError("untrusted_context", "Worker hook binding changed since admission")
    return _decode(content)


def _read_bytes(source: Path, *, override: bool) -> bytes:
    try:
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            owners = {0, os.geteuid()} if override else {0}
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in owners or info.st_mode & 0o022:
                raise HostContextError("untrusted_context", "context file must be regular and protected from other users")
            if not override:
                for parent in source.parents:
                    info = parent.lstat()
                    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                        raise HostContextError("untrusted_context", "default context requires protected root-owned directories")
            content = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        raise HostContextError("missing_context", "host context file is missing") from None
    except OSError:
        raise HostContextError("unreadable_context", "host context file cannot be opened") from None
    if len(content) > _MAX_BYTES:
        raise HostContextError("invalid_schema", "host context file exceeds 64 KiB")
    return content


def _decode(content: bytes) -> Any:
    try:
        return json_depth.loads(content.decode("utf-8"), max_depth=8, object_pairs_hook=_unique_object)
    except HostContextError:
        raise
    except (ValueError, RecursionError):
        raise HostContextError("invalid_schema", "host context must contain valid UTF-8 JSON") from None


def _binding_source(env: Mapping[str, str]) -> tuple[Path, bool]:
    if CONTEXT_ENV in env:
        return _path(env[CONTEXT_ENV], CONTEXT_ENV), True
    return DEFAULT_PATH, False


def _sandbox_state_row(raw: Any, *, override: bool) -> dict[str, Any]:
    if not override:
        raise HostContextError("invalid_role", "a sandbox context requires an explicit state role binding")
    row = _object(raw, "sandbox state context", "schema state_root")
    # A sandbox projection is a closed allowlist, never an extensible full binding.
    if row.keys() - {"schema", "state_root", "host_id", "config_dir"}:
        raise HostContextError("invalid_schema", "sandbox state context has unknown fields")
    return row


def load_host_id() -> str | None:
    """Read the emitter identity without consulting state paths or legacy assertions."""
    source, override = _binding_source(os.environ)
    try:
        raw = _read(source, os.environ, override=override)
    except HostContextError as exc:
        if exc.code == "missing_context" and not override:
            return None
        raise
    if isinstance(raw, dict):
        if raw.get("schema") == SCHEMA:
            return _optional_host_id(raw)
        if raw.get("schema") == _SANDBOX_STATE_SCHEMA:
            return _optional_host_id(_sandbox_state_row(raw, override=override))
    raise HostContextError("invalid_schema", "unrecognized host context schema")


def _is_masked_devnull(source: Path) -> bool:
    """True when ``source`` is a ``/dev/null`` bind-mask inside a sandbox (including user namespaces)."""
    try:
        st = source.lstat()
        null_st = os.stat(os.devnull)
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and st.st_uid == null_st.st_uid and st.st_rdev == null_st.st_rdev


def load_config_dir(*, env: Mapping[str, str] | None = None) -> tuple[Path | None, bool]:
    """Read the optional runtime ``config_dir`` binding without checking unrelated env assertions.

    Returns ``(config_dir, from_override_context)`` where ``from_override_context`` is
    True when the binding came from ``LU_HOST_CONTEXT`` (allowing user-owned test/sandbox
    override directories) and False when read from the system default host context file.
    Raises :class:`HostContextError` on missing explicit ``LU_HOST_CONTEXT``, untrusted
    permissions, malformed JSON, or unrecognized schema. A sandbox ``/dev/null`` bind-mask
    on the default system path (when ``LU_HOST_CONTEXT`` is unset) is treated as absent.
    """
    environ = os.environ if env is None else env
    source, override = _binding_source(environ)
    if not override and _is_masked_devnull(source):
        return None, False
    try:
        raw = _read(source, environ, override=override)
    except HostContextError as exc:
        if exc.code == "missing_context" and not override:
            return None, False
        raise
    if isinstance(raw, dict):
        if raw.get("schema") == SCHEMA:
            if "config_dir" in raw:
                return _path(raw["config_dir"], "config_dir"), override
            return None, override
        if raw.get("schema") == _SANDBOX_STATE_SCHEMA:
            row = _sandbox_state_row(raw, override=override)
            if "config_dir" in row:
                return _path(row["config_dir"], "config_dir"), override
            return None, override
    raise HostContextError("invalid_schema", "unrecognized host context schema")


def _parse(raw: Any) -> HostContext:
    data = _object(
        raw, "context",
        "schema state_root runtime repos products default_product private_tools cto selector_file monitor_url",
    )
    if data["schema"] != SCHEMA:
        raise HostContextError("invalid_schema", f"schema must be {SCHEMA}")
    runtime = _object(data["runtime"], "runtime", "python lu_machinery wheel_sha256")
    repos = {key: _path(path, "repos path") for key, path in _object(data["repos"], "repos").items()}
    if "machinery" not in repos or len(set(repos.values())) != len(repos):
        raise HostContextError("invalid_schema", "repos must bind machinery and use distinct checkout paths")
    products = {}
    for key, value in _object(data["products"], "products").items():
        row = _object(value, "product", "repo python")
        repo = _text(row["repo"], "product repo")
        if repo not in repos:
            raise HostContextError("invalid_schema", "product repo must name a bound checkout")
        products[key] = Product(repo, _path(row["python"], "product python"))
    default = _text(data["default_product"], "default_product")
    if default not in products:
        raise HostContextError("invalid_schema", "default_product must name a bound product")
    tools = {}
    for key, value in _object(data["private_tools"], "private_tools").items():
        row = _object(value, "private tool", "path sha256")
        tools[key] = PrivateTool(_path(row["path"], "private tool path"), _digest(row["sha256"], "private tool sha256"))
    cto = _object(data["cto"], "cto", "workspace starter config_dir")
    return HostContext(
        state_root=_path(data["state_root"], "state_root"),
        runtime=Runtime(
            _path(runtime["python"], "runtime.python"),
            _text(runtime["lu_machinery"], "runtime.lu_machinery"),
            _digest(runtime["wheel_sha256"], "runtime.wheel_sha256"),
            _path(runtime["registration_python"], "runtime.registration_python")
            if "registration_python" in runtime else None,
        ),
        repos=MappingProxyType(repos),
        products=MappingProxyType(products),
        default_product=default,
        private_tools=MappingProxyType(tools),
        cto=CTO(
            workspace=_path(cto["workspace"], "cto.workspace"),
            starter=_path(cto["starter"], "cto.starter"),
            config_dir=_path(cto["config_dir"], "cto.config_dir"),
            lane_pause_file=_path(cto["lane_pause_file"], "cto.lane_pause_file") if "lane_pause_file" in cto else None,
        ),
        selector_file=_path(data["selector_file"], "selector_file"),
        monitor_url=_monitor_url(data["monitor_url"]),
        host=_text(data["host"], "host") if "host" in data else None,
        host_id=_optional_host_id(data),
        config_dir=_path(data["config_dir"], "config_dir") if "config_dir" in data else None,
    )


def _state_assertions(root: Path) -> dict[str, Path]:
    batch = batch_state_dir(root)
    return {
        "LU_STATE_ROOT": root,
        "LEARN_UKRAINIAN_STATE_ROOT": root,
        "LU_TASKS_DIR": batch / "tasks",
        "LEARN_UKRAINIAN_BATCH_STATE_DIR": batch,
        "FLEET_COMMS_ROOT": batch / "fleet-comms" / "v1",
        "LEARN_UKRAINIAN_OWNERSHIP_LEDGER": batch / "tasks" / "write-ownership.sqlite3",
        "LU_GITHUB_CACHE_DIR": batch / "github-client",
    }


def _placed_task_view(expected: Path | str | None, env: Mapping[str, str]) -> bool:
    """A provider's private input view never redirects the authoritative host task store."""
    task = env.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "")
    launch = env.get("LU_PLACED_LAUNCH", "")
    match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]{0,127}):([a-f0-9]{24}):([1-9][0-9]*)", launch)
    if not isinstance(expected, Path) or not match or match[1] != task:
        return False
    run = expected.parent.parent / "hands" / "runs" / match[2]
    view = run / "launches" / match[3] / "out" / ".task"
    if env.get("LU_TASKS_DIR") != str(view) or env.get("LU_PLACED_WORKTREE", str(run / "checkout")) != str(run / "checkout"):
        return False
    try:
        return view.resolve(strict=True) == view and view.is_dir()
    except (OSError, RuntimeError):
        return False


def _check_assertions(assertions: Mapping[str, Path | str | None], env: Mapping[str, str]) -> None:
    for name, expected in assertions.items():
        if name in env and (expected is None or env[name] != str(expected)):
            if name == "LU_TASKS_DIR" and _placed_task_view(expected, env):
                continue
            raise HostContextError("legacy_conflict", f"{name} disagrees with host context")


def _assert_legacy(
    context: HostContext, env: Mapping[str, str], registry: Mapping[str, dict[str, Any]],
) -> None:
    # Check fixed assertions before inspecting any linked-worktree metadata.
    primary = context.repos["machinery"]
    product = context.repos[context.products[context.default_product].repo]
    assertions: dict[str, Path | str | None] = {
        **_state_assertions(context.state_root),
        "LU_GITHUB_SLUG": registry["machinery"]["github"],
        "LEARN_UKRAINIAN_GITHUB_SLUG": registry["machinery"]["github"],
        "LU_PRIMARY_REPO_ROOT": primary,
        "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT": primary,
        "LEARN_UK_REPO_ROOT": product,
        "LU_PYTHON": context.runtime.python,
        "LEARN_UKRAINIAN_PYTHON": context.runtime.python,
        "LEARN_UKRAINIAN_INFRA_PRIVATE_ROOT": context.repos.get("infra-private"),
        "LU_FLEET_REPO_SELECTOR_FILE": context.selector_file,
        "MONITOR_PROJECT_STATE_URL": context.monitor_url.rstrip("/") + "/api/fleet/projects/v1/report",
        # Profiles can redirect packaged policy and cannot assert an equivalent host binding.
        "LU_PROFILE_PATH": None,
    }
    if context.config_dir is not None:
        assertions["LU_CONFIG_DIR"] = context.config_dir
    for name in (
        "LU_MONITOR_LOOPBACK", "MONITOR_API_BASE_URL", "MONITOR_API_URL", "AB_MONITOR_URL",
        "MONITOR_API_URLS", "AB_MONITOR_URLS", "MONITOR_BASE_URLS", "DELEGATE_MONITOR_API",
    ):
        assertions[name] = context.monitor_url
    if "LU_REPOS_ROOT" in env:
        parents = {path.parent for path in context.repos.values()}
        same_layout = len(parents) == 1 and all(
            path.name == registry[key]["local_name"] for key, path in context.repos.items()
        )
        assertions["LU_REPOS_ROOT"] = next(iter(parents)) if same_layout else None
    _check_assertions(assertions, env)
    if (value := env.get("LU_PRODUCT_ROOT")) is not None and value != str(product):
        from lu_machinery.guardrails.worktree_containment import (
            NotAGitRepositoryError,
            resolve_main_root_without_git,
        )

        try:
            worktree = _path(value, "LU_PRODUCT_ROOT")
            if (
                (product / ".worktrees" / "dispatch") in worktree.parents
                and resolve_main_root_without_git(worktree) == product
            ):
                return
        except (HostContextError, NotAGitRepositoryError):
            pass
        raise HostContextError("legacy_conflict", "LU_PRODUCT_ROOT disagrees with host context")


def _outside_git(path: Path, *, code: str, label: str) -> None:
    # A checkout marker may be a directory, a linked-worktree gitfile or a symlink.
    for ancestor in (path, *path.parents):
        try:
            (ancestor / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise HostContextError(code, f"cannot inspect {label} ancestors") from None
        raise HostContextError(code, f"{label} must be outside Git work trees")


def _check_state(root: Path) -> None:
    try:
        resolved = root.resolve(strict=True)
        info = root.stat()
    except (OSError, RuntimeError):
        raise HostContextError("invalid_state_root", "state_root must be an accessible directory") from None
    if resolved != root or not stat.S_ISDIR(info.st_mode):
        raise HostContextError("invalid_state_root", "state_root must be a physical directory")
    _outside_git(root, code="state_root_in_git", label="state_root")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise HostContextError("invalid_state_root", "state_root must be owned by the service user with mode 0700")


def _git(path: Path, *args: str) -> bytes:
    from lu_machinery.orchestration.execution_safe_git import GIT, safe_git_env

    try:
        # Git and its subcommands are fixed by the checker. The binding supplies only path operands.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [GIT, "--no-pager", "--no-lazy-fetch", "-C", str(path), *args],
            cwd="/", env=safe_git_env({}), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=10, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise HostContextError("git_check_failed", "checkout Git metadata could not be verified") from None
    return result.stdout


def _check_repo(path: Path, origins: tuple[str, ...], *, install_hooks: bool = False) -> None:
    try:
        physical = path.resolve(strict=True) == path
        git_dir = path / ".git"
        primary = physical and stat.S_ISDIR(git_dir.lstat().st_mode)
    except (OSError, RuntimeError):
        primary = False
    if not primary:
        raise HostContextError("repo_not_primary", "repo must be a primary checkout with its own Git directory")
    _outside_git(path.parent, code="repo_not_primary", label="checkout parent")
    # The isolated Git environment excludes system, global and injected config.
    # Listing includes primary worktree config when Git's extension enables it.
    config = _git(path, "config", "--no-includes", "--null", "--list")
    urls = []
    legacy_hooks_path = False
    for entry in config.removesuffix(b"\0").split(b"\0"):
        key, _, value = entry.partition(b"\n")
        if key == b"remote.origin.url":
            urls.append(value)
        elif install_hooks and not legacy_hooks_path and entry == b"core.hookspath\n.githooks":
            legacy_hooks_path = True
        elif not (_SAFE_REPO_CONFIG.fullmatch(key) or (_REMOTE_SELECTION_KEYS.fullmatch(key) and value == b"origin")):
            raise HostContextError("repo_origin_mismatch", "checkout contains unsupported Git config")
    if len(urls) != 1:
        raise HostContextError("repo_origin_mismatch", "checkout must declare exactly one unambiguous origin")
    if urls[0].lower() not in {value.encode("ascii").lower() for value in origins}:
        raise HostContextError("repo_origin_mismatch", "checkout origin must match the packaged registry")
    layout = _git(
        path, "rev-parse", "--path-format=absolute", "--is-inside-work-tree",
        "--show-toplevel", "--absolute-git-dir", "--git-common-dir",
    )
    if layout != b"\n".join([b"true", os.fsencode(path), os.fsencode(git_dir), os.fsencode(git_dir), b""]):
        raise HostContextError("repo_not_primary", "Git must report the bound checkout as its primary work tree")

    if legacy_hooks_path:
        if (git_dir / "config").is_symlink():
            raise HostContextError("repo_origin_mismatch", "legacy hooks migration requires physical repository config")
        local_value = _git(path, "config", "--local", "--no-includes", "--null", "--get-all", "core.hooksPath")
        if local_value != b".githooks\0":
            raise HostContextError("repo_origin_mismatch", "legacy hooks path must be in repository-local config")


_VERSION_PROBE = (
    "import importlib.metadata as m, pathlib, lu_machinery; "
    "d = m.distribution('lu-machinery'); "
    "p = pathlib.Path(lu_machinery.__file__).resolve(); "
    "print(d.version) if p == d.locate_file('lu_machinery/__init__.py').resolve() else exit(1)"
)


def _own_version() -> str:
    """What ``_VERSION_PROBE`` prints, read in this process."""
    from importlib import metadata

    import lu_machinery

    distribution = metadata.distribution("lu-machinery")
    package = Path(str(lu_machinery.__file__)).resolve()
    if package != Path(str(distribution.locate_file("lu_machinery/__init__.py"))).resolve():
        raise OSError("lu_machinery was not imported from its installed distribution")
    return distribution.version


def _check_python(path: Path, version: str) -> None:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise HostContextError("invalid_interpreter", "configured Python must be an executable file")
    try:
        if sys.flags.isolated and path == Path(sys.executable) and path.parents[1] == Path(sys.prefix):
            # This process already is the probe: the same interpreter, isolated the same way.
            # The prefix is fixed at start and proves it; the executable's name alone does not.
            if _own_version() != version:
                raise HostContextError("interpreter_version_mismatch", "configured Python reports a different machinery version")
            return
        # The protected binding names the interpreter. Its flags and probe are constants and use no shell.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [path, "-I", "-B", "-c", _VERSION_PROBE],
            cwd="/", env={}, stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True,
        )
    except (OSError, ImportError, KeyError, subprocess.SubprocessError):
        raise HostContextError("invalid_interpreter", "configured Python cannot import its installed machinery distribution") from None
    if result.stdout != (version + "\n").encode("utf-8"):
        raise HostContextError("interpreter_version_mismatch", "configured Python reports a different machinery version")


def _check_private_tool(tool: PrivateTool) -> None:
    try:
        if tool.path.parent.resolve(strict=True) != tool.path.parent:
            raise HostContextError("invalid_private_tool", "private tool must use a physical path")
        _outside_git(tool.path.parent, code="invalid_private_tool", label="private tool")
        with os.fdopen(os.open(tool.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise HostContextError("invalid_private_tool", "private tool must be a regular file")
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        raise HostContextError("invalid_private_tool", "private tool cannot be opened") from None
    if digest != tool.sha256:
        raise HostContextError("private_tool_digest_mismatch", "private tool digest differs from its binding")


def _load_binding(
    raw: Any, env: Mapping[str, str], *, running_python: Path | None = None,
) -> tuple[HostContext, Mapping[str, dict[str, Any]]]:
    context = _parse(raw)
    from lu_machinery.common.git_credentials import repository_registry
    from lu_machinery.config_layer.loader import resolve_override_dir

    if context.config_dir is not None:
        _outside_git(context.config_dir, code="config_dir_in_git", label="config_dir")
        if context.config_dir == DEFAULT_PATH or DEFAULT_PATH.is_relative_to(context.config_dir):
            raise HostContextError("invalid_schema", "config_dir must not contain the host binding file")
        _check_assertions({"LU_CONFIG_DIR": context.config_dir}, env)
    try:
        # Isolated consumers supply their own binding. Never cache it as the process default.
        registry = (repository_registry(REGISTRY_PATH) if env is os.environ else
                    repository_registry(REGISTRY_PATH, config=resolve_override_dir(env=env)))
    except (OSError, ValueError):
        raise HostContextError("invalid_registry", "packaged fleet registry cannot be loaded") from None
    if not context.repos.keys() <= registry.keys():
        raise HostContextError("unknown_repo", "repos must use packaged fleet registry keys")
    _assert_legacy(context, env, registry)
    if running_python is not None and running_python != context.runtime.python:
        raise HostContextError("interpreter_binding_mismatch", "entry must use the bound machinery interpreter")
    return context, registry


def _validate_binding(
    context: HostContext, registry: Mapping[str, dict[str, Any]], *,
    role: str, invocation_repo: str | None = None, install_hooks: bool = False,
) -> None:
    from lu_machinery.common.git_credentials import canonical_origins

    required_repos = (
        ("machinery", context.products[context.default_product].repo) if role == "hook" else context.repos
    )
    if invocation_repo is not None:
        required_repos = (*required_repos, invocation_repo)
    for key in dict.fromkeys(required_repos):
        try:
            # R1 verifies the packaged identity. Credential use still requires
            # the selector and its existing independent trust checks.
            row = registry[key]
            origins = canonical_origins({"github": row["github"], "transport": row.get("transport", "ssh")})
        except (OSError, ValueError):
            raise HostContextError("invalid_repo_binding", "cannot select the registered repository origin") from None
        _check_repo(context.repos[key], origins, install_hooks=install_hooks and key == invocation_repo)

    if role == "hook":
        return
    interpreters = dict.fromkeys((context.runtime.python, *(product.python for product in context.products.values())))
    for interpreter in interpreters:
        _check_python(interpreter, context.runtime.lu_machinery)
    for tool in context.private_tools.values():
        _check_private_tool(tool)


def load_host_context(
    *, role: str = "all", env: Mapping[str, str] | None = None,
) -> HostContext | SandboxStateContext:
    """Read a fresh binding. A projected binding serves only the state role."""
    if role not in {"all", "state"}:
        raise HostContextError("invalid_role", "role must be all or state")
    env = os.environ if env is None else env
    source, override = _binding_source(env)
    raw = _read(source, env, override=override)
    if isinstance(raw, dict) and raw.get("schema") == _SANDBOX_STATE_SCHEMA:
        if role != "state":
            raise HostContextError("invalid_role", "a sandbox context requires an explicit state role binding")
        row = _sandbox_state_row(raw, override=override)
        host_id = _optional_host_id(row)
        root = _path(row["state_root"], "state_root")
        cfg_dir = _path(row["config_dir"], "config_dir") if "config_dir" in row else None
        if cfg_dir is not None:
            _outside_git(cfg_dir, code="config_dir_in_git", label="config_dir")
        assertions = _state_assertions(root)
        if cfg_dir is not None:
            assertions["LU_CONFIG_DIR"] = cfg_dir
        _check_assertions(assertions, env)
        _check_state(root)
        return SandboxStateContext(root, source, host_id, cfg_dir)
    context, registry = _load_binding(raw, env)
    _check_state(context.state_root)
    if role == "all":
        _validate_binding(context, registry, role=role)
    return context


def hook_interpreter() -> Path:
    """Render the host entry even when the deploy check runs on an admitted release."""
    context = load_host_context(role="state")
    if isinstance(context, SandboxStateContext):
        raise HostContextError("invalid_role", "hook registration requires a full host binding")
    env = os.environ
    projected = _HOOK_CONTEXT in env and env.get(CONTEXT_ENV) == env[_HOOK_CONTEXT]
    if not projected:
        if context.runtime.registration_python is not None:
            raise HostContextError("untrusted_context", "only a worker hook projection can carry a registration entry")
        return context.runtime.python
    if context.runtime.registration_python is None:
        raise HostContextError("untrusted_context", "worker hook registration entry is missing")
    # A digest alone cannot authorize a different command. Recheck the admitted
    # entry against the original binding, including after a runtime switch.
    _worker_hook_path(env)
    source, override = _original_hook_binding(env)
    live = _parse(_read(source, env, override=override))
    _check_worker_binding(live, context, env[_HOOK_DIGEST])
    return live.runtime.python


def project_worker_hook_context(env: dict[str, str]) -> None:
    """Pin a write worker's hook runtime before launch, leaving its shell's host binding alone."""
    source, override = _binding_source(env)
    try:
        raw = _read(source, env, override=override)
    except HostContextError as exc:
        if exc.code == "missing_context" and not override:
            return  # Unbound development checkout.
        raise
    context, _ = _load_binding(raw, env)
    _check_state(context.state_root)
    python = context.runtime.python
    # Resolve the switchable venv directory, never bin/python's link to the base interpreter.
    try:
        pinned = python.parent.resolve(strict=True) / python.name
    except OSError:
        raise HostContextError("invalid_interpreter", "cannot resolve the bound runtime directory") from None
    _check_python(pinned, context.runtime.lu_machinery)
    if pinned == python:
        return
    raw["runtime"]["registration_python"] = str(python)
    raw["runtime"]["python"] = str(pinned)
    content = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode()
    if len(content) > _MAX_BYTES:
        raise HostContextError("invalid_schema", "projected host context exceeds 64 KiB")
    digest = hashlib.sha256(content).hexdigest()
    _record_admission(context.state_root, digest, content)
    scratch = _path(env.get("LU_TASK_SCRATCH"), "LU_TASK_SCRATCH")
    with tempfile.NamedTemporaryFile(dir=scratch, prefix=".worker-hook-", suffix=".json", delete=False) as binding:
        binding.write(content)
    env[_HOOK_CONTEXT] = binding.name
    env[_HOOK_DIGEST] = digest


def _admission_record(state_root: Path, digest: str) -> Path:
    """Where admission keeps a projection's bytes, outside every task's scratch. Equal projections share one file."""
    return batch_state_dir(state_root) / "worker-hook-bindings" / f"{digest}.json"


def _record_admission(state_root: Path, digest: str, content: bytes) -> None:
    record = _admission_record(state_root, digest)
    try:
        record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A private directory takes a half-written copy with it when the write fails.
        with tempfile.TemporaryDirectory(dir=record.parent, prefix=".admission-") as staging:
            staged = Path(staging, record.name)
            staged.touch(mode=0o600)
            staged.write_bytes(content)
            staged.replace(record)
    except OSError:
        raise HostContextError("admission_unrecorded", "cannot record the worker's admitted host binding") from None


def _was_admitted(state_root: Path, digest: str) -> bool:
    """Whether admission recorded these exact bytes. ``digest`` is one that ``_read`` has checked."""
    try:
        content = _read_bytes(_admission_record(state_root, digest), override=True)
    except HostContextError as exc:
        if exc.code == "missing_context":
            return False
        raise
    return hashlib.sha256(content).hexdigest() == digest


def _check_hook_release(entry: Path, pinned: Runtime) -> None:
    """A scratch path and its digest cannot authorize an executable.

    Only the protected entry's own interpreter or a published physical sibling
    can run. Both installers use version and wheel digest, with an optional
    rebuild timestamp or peer interpreter digest. Never execute a scratch path
    to find out whether it qualifies.
    """
    try:
        current = entry.parent.resolve(strict=True)
        candidate = pinned.python.parent.resolve(strict=True)
    except OSError:
        raise HostContextError("invalid_interpreter", "admitted runtime directory is unavailable") from None
    if candidate != pinned.python.parent or candidate.name != current.name or pinned.python.name != entry.name:
        raise HostContextError("untrusted_context", "hook interpreter does not match the bound interpreter layout")
    if candidate == current:
        return
    release = f"{pinned.lu_machinery}-{pinned.wheel_sha256[:12]}"
    if (candidate.parent.parent != current.parent.parent
            or not re.fullmatch(re.escape(release) + r"(?:-[0-9]+|-py[0-9a-f]{12})?", candidate.parent.name)):
        raise HostContextError("untrusted_context", "hook interpreter is outside the bound releases")


def _worker_hook_path(env: Mapping[str, str]) -> Path:
    if (env.get("LEARN_UKRAINIAN_DISPATCH_AGENT") not in {"agy", "claude", "codex"}
            or not env.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID")):
        raise HostContextError("untrusted_context", "worker hook binding requires a dispatched worker")
    path = _path(env.get(_HOOK_CONTEXT), _HOOK_CONTEXT)
    if path.parent != _path(env.get("LU_TASK_SCRATCH"), "LU_TASK_SCRATCH"):
        raise HostContextError("untrusted_context", "Worker hook binding is outside task scratch")
    return path


def _original_hook_binding(env: Mapping[str, str]) -> tuple[Path, bool]:
    if _HOOK_ORIGIN not in env:
        raise HostContextError("untrusted_context", "hook entry must start with the host binding")
    original = env[_HOOK_ORIGIN]
    source, override = (_path(original, _HOOK_ORIGIN), True) if original else (DEFAULT_PATH, False)
    if str(source) == env[_HOOK_CONTEXT]:
        raise HostContextError("untrusted_context", "hook projection cannot be the original binding")
    return source, override


def _check_worker_binding(live: HostContext, pinned: HostContext, digest: str) -> None:
    """Judge a worker by the binding it was admitted with. The live one may have changed since (#3370).

    The projection lies in the worker's scratch, so it needs an authority outside it: the copy that admission
    recorded or, without one, the live binding. ``private_tools`` may differ there. No hook reads it, and its
    paths carry a digest that an install can change; it stopped the workers in #3370.
    """
    registration = pinned.runtime.registration_python
    # Older projections lack the registration entry. They still need to run
    # their admitted hooks when a newer bootstrap takes over.
    if ((replace(pinned, runtime=live.runtime, private_tools=live.private_tools) != live
            and not _was_admitted(live.state_root, digest))
            or (registration is not None and registration != live.runtime.python)):
        raise HostContextError("interpreter_binding_mismatch", "Worker hook host binding changed since admission")
    _check_hook_release(live.runtime.python, pinned.runtime)


def agy_projected_host_binding(env: Mapping[str, str]) -> bool:
    """Recognize the read-only default projection, including after a worker hook pins its runtime.

    The hook origin is only a hint. Recheck the snapshot against the projected default without
    loading the registry (its installed reader calls us). Never resolve installed settings from scratch.
    """
    uid = os.geteuid()
    direct = env.get(CONTEXT_ENV) == str(DEFAULT_PATH)
    if uid == 0 or (not direct and env.get(_HOOK_ORIGIN) != str(DEFAULT_PATH)):
        return False
    try:
        info = DEFAULT_PATH.lstat()
        if not (stat.S_ISREG(info.st_mode) and info.st_uid == uid and os.statvfs(DEFAULT_PATH).f_flag & os.ST_RDONLY):
            return False
        if not direct:
            path = _worker_hook_path(env)
            if env.get(CONTEXT_ENV) != str(path):
                return False
            live = _parse(_read(DEFAULT_PATH, env, override=True))
            pinned = _parse(_read(path, env, override=True))
            _check_worker_binding(live, pinned, env[_HOOK_DIGEST])
        return True
    except (OSError, HostContextError):
        return False


def worker_hook_environment() -> dict[str, str] | None:
    """Check the deployed entry and the admission snapshot before switching to the pinned release.

    The admitted release then checks the whole environment against the admission snapshot. Here the live
    binding supplies only the entry and the place of the admission records.
    """
    env = os.environ.copy()
    if _HOOK_CONTEXT not in env and _HOOK_DIGEST not in env:
        return None
    path = _worker_hook_path(env)
    source, override = _binding_source(env)
    entry = Path(sys.executable)
    nested = source == path
    if nested:
        # A physical child validates its projection in load_hook_context. A nested Git
        # delegator instead starts on the host pointer with its parent's exports.
        if entry.parent.resolve(strict=True) == entry.parent:
            return None
        source, override = _original_hook_binding(env)
    live = _parse(_read(source, env, override=override))
    pinned = _parse(_read(path, env, override=True))
    # Check the two aliases that are replaced below: a nested delegator inherits the admitted interpreter.
    inherited = (pinned if nested else live).runtime.python
    _check_assertions({"LU_PYTHON": inherited, "LEARN_UKRAINIAN_PYTHON": inherited}, env)
    if entry != live.runtime.python:
        raise HostContextError("interpreter_binding_mismatch", "entry must use the bound machinery interpreter")
    _check_worker_binding(live, pinned, env[_HOOK_DIGEST])
    python = str(pinned.runtime.python)
    env[_HOOK_ORIGIN] = str(source) if override else ""
    env[CONTEXT_ENV] = str(path)
    env.update(LU_PYTHON=python, LEARN_UKRAINIAN_PYTHON=python)
    return env


def project_sandbox_state(
    directory: Path, *, env: Mapping[str, str] | None = None,
) -> SandboxStateContext | None:
    """Validate before entering the sandbox and write only its state binding.

    The caller owns the private directory and mounts the resulting file read-only.
    """
    env = os.environ if env is None else env
    try:
        context = load_host_context(role="state", env=env)
    except HostContextError as exc:
        if exc.code == "missing_context" and CONTEXT_ENV not in env:
            return None
        raise
    projected = {"schema": _SANDBOX_STATE_SCHEMA, "state_root": str(context.state_root)}
    if context.host_id is not None:
        projected["host_id"] = context.host_id
    if context.config_dir is not None:
        projected["config_dir"] = str(context.config_dir)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".host-state-", suffix=".json", delete=False,
    ) as binding:
        json.dump(projected, binding)
    return SandboxStateContext(context.state_root, Path(binding.name), context.host_id, context.config_dir)


def default_binding_bytes() -> bytes | None:
    """The default full binding's bytes, read under its root-ownership checks; None when the host has none.

    For a launcher whose unprivileged user namespace shows root's files as the overflow user
    (``agy_sandbox._host_projections``): it binds these bytes read-only at :data:`DEFAULT_PATH` and names
    that path in :data:`CONTEXT_ENV`, whose readers accept a file of their own user. Only a full binding
    qualifies, so the projection accepts nothing the default path would refuse.
    """
    try:
        content = _read_bytes(DEFAULT_PATH, override=False)
    except HostContextError as exc:
        if exc.code == "missing_context":
            return None
        raise
    raw = _decode(content)
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise HostContextError("invalid_schema", f"schema must be {SCHEMA}")
    return content


def invocation_checkout(directory: Path) -> tuple[Path, Path] | None:
    """Return the nearest checkout and its primary without running Git."""
    from lu_machinery.guardrails.worktree_containment import (
        NotAGitRepositoryError,
        resolve_main_root_without_git,
    )

    try:
        physical = directory.resolve(strict=True)
        _path(os.fspath(physical), "invocation directory")
        if not physical.is_dir():
            raise NotADirectoryError
        for checkout in (physical, *physical.parents):
            try:
                (checkout / ".git").lstat()
            except FileNotFoundError:
                continue
            primary = resolve_main_root_without_git(checkout)
            _path(os.fspath(primary), "invocation primary")
            if os.path.lexists(primary / ".git" / "commondir"):
                raise NotAGitRepositoryError
            return checkout, primary
    except (OSError, RuntimeError, ValueError):
        raise HostContextError("invalid_invocation_git", "invocation directory or its Git metadata is invalid") from None
    return None


def load_hook_context(
    directory: Path, *, require_checkout: bool = False, outside_checkout: bool = False,
    launcher: bool = False, _install_hooks: bool = False,
) -> tuple[HostContext, tuple[Path, Path] | None]:
    """Validate the binding and check invocation metadata without deriving authority from it.

    A hook entry must run on the runtime interpreter. ``launcher`` is for a process that provisions
    hooks before a provider starts, such as a dispatch supervisor on a product interpreter running a
    bound review attempt (#1814): it may run on the runtime or a registered product interpreter.
    """
    env = os.environ
    source, override = _binding_source(env)
    raw = _read(source, env, override=override)
    running = Path(sys.executable)
    context, registry = _load_binding(raw, env, running_python=None if launcher else running)
    if launcher and running not in {context.runtime.python, *(p.python for p in context.products.values())}:
        raise HostContextError("interpreter_binding_mismatch", "launcher must use a bound machinery or product interpreter")
    _check_state(context.state_root)
    _check_python(context.runtime.python, context.runtime.lu_machinery)
    checkout = invocation_checkout(directory)
    if outside_checkout and checkout is not None:
        raise HostContextError("invocation_inside_checkout", "workspace must be outside every Git checkout")
    invocation_repo = None
    if require_checkout or _install_hooks:
        if checkout is None:
            raise HostContextError("invocation_git_missing", "Git hook requires an invocation checkout")
        invocation_repo = next((key for key, path in context.repos.items() if path == checkout[1]), None)
        if invocation_repo is None:
            raise HostContextError("invocation_repo_unbound", "Git hook checkout is outside the host repository bindings")
    _validate_binding(context, registry, role="hook", invocation_repo=invocation_repo, install_hooks=_install_hooks)
    return context, checkout


def hook_environment(context: HostContext) -> dict[str, str]:
    """Project the validated binding into the existing hook and launcher interfaces."""
    return {
        "LU_STATE_ROOT": os.fspath(context.state_root),
        "LU_PRIMARY_REPO_ROOT": os.fspath(context.repos["machinery"]),
        "LU_PRODUCT_ROOT": os.fspath(context.repos[context.products[context.default_product].repo]),
        "LU_PYTHON": os.fspath(context.runtime.python),
    }


def _shell_context(directory: Path, *, require_checkout: bool, outside_checkout: bool, install_hooks: bool) -> int:
    """Emit shell assignments only after all required inputs have validated."""
    try:
        # Git hooks enter here directly, without the provider's native bootstrap.
        options = [f"--directory={directory}"]
        if require_checkout:
            options.append("--require-checkout")
        if outside_checkout:
            options.append("--outside-checkout")
        if install_hooks:
            options.append("--install-hooks")
        if (pinned := worker_hook_environment()) is not None:
            # Previously admitted releases only print LU_PYTHON. The *entry* must
            # supply the corresponding context for the next hook in the chain.
            try:
                result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    [pinned["LU_PYTHON"], "-I", "-B", "-m", "lu_machinery.host_context", "shell", *options],
                    env=pinned, stdout=subprocess.PIPE, timeout=30, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise HostContextError("hook_exec_failed", "admitted interpreter could not run the hook") from None
            if result.returncode:
                return 2
            sys.stdout.buffer.write(result.stdout)
            for name in (CONTEXT_ENV, _HOOK_ORIGIN, "LEARN_UKRAINIAN_PYTHON"):
                print(f"export {name}={shlex.quote(pinned[name])}")
            return 0
        context, checkout = load_hook_context(
            directory, require_checkout=require_checkout, outside_checkout=outside_checkout, _install_hooks=install_hooks,
        )
    except HostContextError as exc:
        print(f"HOOK-BOOTSTRAP-FAILED: [{exc.code}] {exc}", file=sys.stderr)
        return 2

    environment = hook_environment(context)
    environment["LU_MACHINERY_CODE_ROOT"] = os.fspath(Path(__file__).resolve().parent.parent)
    for name, value in environment.items():
        print(f"export {name}={shlex.quote(value)}")
    if checkout is not None:
        target, primary = map(os.fspath, checkout)
        print(f"worktree_root={shlex.quote(target)}")
        print(f"main_root={shlex.quote(primary)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Validate the machinery.host.v1 host binding.\n"
            "Run at startup or check a scratch binding selected by LU_HOST_CONTEXT."
        ),
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.host_context check --json\n"
            "  .venv/bin/python -I -m lu_machinery.host_context check --role state\n"
            "Outputs: one receipt on stdout. No state is written.\n"
            "Exit codes: 0 valid, 1 refused, 2 CLI syntax error.\n"
            "Related: REBUILD-PLAN-1126 R1, machinery.host.v1."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=["check", "shell"], help="check the binding or print shell assignments")
    parser.add_argument("--role", default="all", help="validation scope: all (default), or state")
    parser.add_argument("--json", action="store_true", help="emit a JSON receipt; defaults to a text result")
    parser.add_argument("--directory", type=Path, default=Path("."), help="invocation directory for shell")
    checkout_mode = parser.add_mutually_exclusive_group()
    checkout_mode.add_argument("--require-checkout", action="store_true", help="require a bound invocation checkout for shell")
    checkout_mode.add_argument("--outside-checkout", action="store_true", help="require a non-Git invocation directory for shell")
    checkout_mode.add_argument("--install-hooks", action="store_true", help="permit migration of a repository-local .githooks setting")
    args = parser.parse_args(argv)
    if args.install_hooks and args.command != "shell":
        parser.error("--install-hooks requires shell")
    if args.command == "shell":
        return _shell_context(
            args.directory, require_checkout=args.require_checkout, outside_checkout=args.outside_checkout,
            install_hooks=args.install_hooks,
        )
    receipt: dict[str, Any] = {"schema": SCHEMA, "ok": True}
    try:
        load_host_context(role=args.role)
    except HostContextError as exc:
        receipt.update(ok=False, code=exc.code, message=str(exc))
    if args.json:
        print(json.dumps(receipt))
    elif receipt["ok"]:
        print(f"{SCHEMA} {args.role} check passed")
    else:
        print(f"{receipt['code']}: {receipt['message']}")
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

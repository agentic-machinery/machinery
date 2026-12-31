"""OS-enforced read-only boundary for dispatched AGY runs (C-3027).

AGY has no per-run write lock of its own: ``--sandbox`` restricts only its terminal, and where that
sandbox is unavailable AGY continues in its default mode and edits. So a read-only AGY dispatch never
launches AGY directly. ``providers/agy.py`` returns this module's launcher, which:

* stages a private scratch with two parts. The writable runtime holds AGY's HOME (a regular-file copy
  of the AGY OAuth token, a Sources-only MCP config, AGY state and caches), TMPDIR and the AGY log.
  The read-only boundary directory holds the projected canary, egress forwarder, Sources stdio
  client and ``gh`` shim, the namespace's passwd and group files, the canary plan and its sockets;
* serves Sources through a parent-owned relay that forwards only the tools the server annotates
  read-only (``sources_read_only``) and counts completed calls by matching call and result ids;
* lets AGY reach the network only through the CONNECT-only egress proxy of formal review attempts:
  any public host over HTTPS (operator decision 2026-11-10), each destination recorded in the
  receipt, host, loopback and private addresses refused. The same proxy answers plain-HTTP GET reads
  of the Monitor API's read routes (``MonitorReadEgress``, #2468) by sending its own GET from the host;
* runs the read-only ``gh`` forms on the host through ``_GhBroker`` (argv only, no shell, no token
  inside), so AGY can read, list and search GitHub issues, pull requests and runs;
* relays a question and a final report to the task's dispatcher through the host Fleet broker.
  The worker gets only the publish verb and no access to the Fleet store;
* runs AGY under bubblewrap (``review.isolation``). The root is empty except for read-only binds of
  the system runtime, the AGY binary, the task worktree, its Git metadata, the project virtual environment
  (exposed as the worktree's untracked ``.venv`` link so reviews can run the interpreter and tests), the pinned
  worker Python that plain ``python`` starts, the links of ``/etc/alternatives`` and the selected primary databases and their existing sidecars. PID, IPC, UTS and network namespaces and procfs are private, every capability is
  dropped and the root is remounted read-only, so the runtime (which holds TMPDIR) and, with
  ``--task-artifacts``, the task's own ``<task-id>.artifacts`` directory (the grant
  ``write_boundary.grant_task_artifacts`` gives read-only Claude and Codex runs) are the only
  writable paths. The launcher always passes it, so a read-only report outlives the scratch;
* copies each explicit input's hashed bytes into the private scratch and bind-mounts that
  copy read-only at ``/agy-inputs/<n>``. The host path is not mounted. A file that is missing or
  whose digest changed is refused before AGY starts;
* runs the canary as the sandbox's first process and starts AGY only after the launcher has checked
  every probe outcome: EROFS on the worktree, Git metadata and database targets; host credentials,
  control services and sockets unreachable; the scratch positive control succeeded;
* compares the worktree head and status before and after the run.

The receipt it writes beside the task record (outside the sandbox) is the run's only source of
sandbox evidence and Sources call count; ``verify`` checks it for the worker. Before the scratch
is removed, each saved Sources tool body is copied out with the adapter's existing inliner so the
worker can put that body, or a missing-body reason, on the retained stream. Any setup or canary
failure refuses the run, which never falls back to an unsandboxed AGY. A read-only bind is a live
view of host files, not a snapshot: input drift is detected by the before/after comparison, not
prevented.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import hashlib
import http.client
import json
import os
import platform
import re
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from lu_machinery import host_context
from lu_machinery.agent_runtime.agy_accounts import DEFAULT_AGY_ACCOUNT, resolve_agy_account_label
from lu_machinery.agent_runtime.attempt_network import AttemptEgress
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import (
    ProductRootError,
    configured_interpreter,
    machinery_path,
    main_checkout_root,
    product_root,
)
from lu_machinery.common.scratch import ensure_scratch_root

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import BinaryIO

    from lu_machinery.dispatcher.write_boundary import _Broker
    from lu_machinery.orchestration.fleet_repos import FleetRepo

# The machinery package's canonical import name: the unresolved name of its directory.
_PACKAGE = Path(__file__).absolute().parents[1].name
SCHEMA = 1
REFUSED = 125
RECEIPT_SUFFIX = ".sandbox.json"
# Run by path under -I so neither the worktree (the launch cwd) nor PYTHONPATH supplies this code.
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    f"from {_PACKAGE}.dispatcher.agy_sandbox import main; raise SystemExit(main(sys.argv[2:]))"
)
_PROJECTED = {
    "canary.py": machinery_path("dispatcher/agy_canary.py"),
    "forwarder.py": machinery_path("agent_runtime/attempt_forwarder.py"),
    "stdio.py": machinery_path("agent_runtime/attempt_proxy.py"),
}
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_AGY_AUTH = ("AGY_API_KEY", "AGY_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY")
# Host paths that hold credentials or project control state; each one present must be absent inside.
_HOST_SECRETS = (
    ".ssh", ".gnupg", ".netrc", ".git-credentials", ".gitconfig", ".config/gh", ".config/git",
    ".config/learn-ukrainian", ".codex", ".claude", ".claude-b", ".claude.json", ".gemini", ".cursor",
    ".docker", ".kube", ".aws", ".local/share/keyrings",
)
# The Monitor API and the Sources HTTP service listen on the host's loopback.
_CONTROL_PORTS = (8765, 8766)
_CONTROL_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock", "/run/podman/podman.sock", "/run/dbus/system_bus_socket")
_SOURCES_PHASE = {"initialize": "initialize", "notifications/initialized": "initialized",
                  "notifications/cancelled": "cancel", "tools/list": "list", "tools/call": "read", "ping": "ping"}
_MAX_LINE = 8 << 20
_CANARY_TIMEOUT = 60
_GIT_TIMEOUT = 120
_UV_SYNC_TIMEOUT = 180
# Explicit inputs stay outside the worktree. Each one is one read-only file bind, not a directory.
INPUT_MOUNT = "/agy-inputs"
MAX_INPUTS = 8
MAX_INPUT_BYTES = 8 << 20
# The read-only gh forms the boundary relays, each with every flag it admits (gh 2.98) and that flag's arity:
# value flags take the next argument (or ``=VALUE``), boolean flags none. Arity is per form because one letter
# differs between forms (``-a`` is run view's --attempt, pr list's --assignee and run list's boolean --all);
# reading a boolean as valued would skip the check of the word after it (a ``-R``). Any flag not listed is
# refused, so a flag gh adds later cannot change what the relay reads. --repo/-R is handled apart; --web/-w (a
# browser on the host), --owner and --visibility (they select repositories) are never listed. run list is not
# relayed: pr checks gives a PR's runs, and the full-send chain reads no other listing.
_GH_JSON = {"--json": True, "--jq": True, "-q": True, "--template": True, "-t": True, "--help": False}
_GH_READS = {
    ("pr", "view"): {**_GH_JSON, "--comments": False, "-c": False},
    ("pr", "diff"): {"--allow-escape-sequences": False, "--color": True, "--exclude": True, "-e": True,
                     "--name-only": False, "--patch": False, "--help": False},
    ("pr", "checks"): {**_GH_JSON, "--fail-fast": False, "--interval": True, "-i": True, "--required": False,
                       "--watch": False},
    ("pr", "list"): {**_GH_JSON, "--app": True, "--assignee": True, "-a": True, "--author": True, "-A": True,
                     "--base": True, "-B": True, "--draft": False, "-d": False, "--head": True, "-H": True,
                     "--label": True, "-l": True, "--limit": True, "-L": True, "--state": True, "-s": True},
    ("issue", "view"): {**_GH_JSON, "--comments": False, "-c": False},
    ("issue", "list"): {**_GH_JSON, "--app": True, "--assignee": True, "-a": True, "--author": True, "-A": True,
                        "--label": True, "-l": True, "--limit": True, "-L": True, "--mention": True,
                        "--milestone": True, "-m": True, "--search": True, "-S": True, "--state": True, "-s": True,
                        "--type": True},
    ("search", "issues"): {**_GH_JSON, "--app": True, "--assignee": True, "--author": True, "--closed": True,
                           "--commenter": True, "--comments": True, "--created": True, "--include-prs": False,
                           "--interactions": True, "--involves": True, "--label": True, "--limit": True, "-L": True,
                           "--locked": False, "--match": True, "--mentions": True, "--milestone": True,
                           "--no-assignee": False, "--no-label": False, "--no-milestone": False, "--order": True,
                           "--reactions": True, "--sort": True, "--state": True, "--updated": True},
    ("run", "view"): {**_GH_JSON, "--attempt": True, "-a": True, "--exit-status": False, "--job": True, "-j": True,
                      "--log": False, "--log-failed": False, "--verbose": False, "-v": False},
}
# The forms whose words become a GitHub search query (#2468). gh adds ``repo:OWNER/REPO`` for the one repository
# the relay names, and GitHub ORs a second ``repo:`` and lets OR, NOT and parentheses regroup the query, so a
# listing could reach every repository the host login reads. In these forms every flag value (output formatting
# aside) and every operand is search text, and :func:`_gh_search_refusal` admits only a plain conjunction: words and
# the qualifiers below, each optionally negated, none of which names another repository, owner or user.
_GH_SEARCHES = frozenset({("issue", "list"), ("search", "issues")})
_GH_FORMATTING = frozenset({"--json", "--jq", "-q", "--template", "-t"})
_GH_QUALIFIERS = frozenset({
    "assignee", "author", "closed", "commenter", "comments", "created", "in", "interactions", "involves", "is",
    "label", "linked", "mentions", "milestone", "no", "reactions", "reason", "sort", "state", "type", "updated",
})
# One search word: letters (any script), digits and a few ASCII marks; never a colon, quote, parenthesis or backslash.
_GH_SEARCH_WORD = re.compile(r"[\w.#@/*+=<>,-]{1,256}")
_GH_SEARCH_OPERATORS = frozenset({"or", "and", "not"})
_GH_TIMEOUT = 300
_GH_MAX_REQUEST = 1 << 20
# A number, #number or branch name: never a host, URL or OWNER/REPO#N selector.
_GH_OPERAND = re.compile(r"#?[A-Za-z0-9._/-]+")
# The one value --repo/-R accepts: OWNER/REPO on github.com. HOST/OWNER/REPO and URLs name another host.
_GH_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_GH_SHIM = '''#!{interpreter} -I
import json, os, runpy, socket, sys
_json_loads = runpy.run_path(os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir,
    "json_depth.py"))["loads"]
directory = os.open(os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir), os.O_RDONLY)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as relay:
    relay.connect(f"/proc/self/fd/{{directory}}/gh.sock")  # avoids the sockaddr_un length limit
    # GH_REPO and GH_HOST go along so the relay checks them; the host's gh never sees the shell's environment.
    selectors = {{name: os.environ[name] for name in ("GH_REPO", "GH_HOST") if name in os.environ}}
    relay.sendall(json.dumps({{"argv": sys.argv[1:], "environment": selectors}}).encode())
    relay.shutdown(socket.SHUT_WR)
    reply = _json_loads(b"".join(iter(lambda: relay.recv(65536), b"")), max_depth=512)
sys.stdout.write(reply["stdout"])
sys.stdout.flush()
sys.stderr.write(reply["stderr"])
sys.exit(reply["returncode"])
'''


class Refused(RuntimeError):
    """The boundary cannot be proven; AGY does not start."""


def unavailable() -> str | None:
    """Why this host cannot start the boundary, or None. Admission checks this; the launch proves it."""
    return _unavailable(require_overlay=False)


def native_unavailable() -> str | None:
    """The native boundary also needs writable overlays for its private HOME."""
    return _unavailable(require_overlay=True)


def _unavailable(*, require_overlay: bool) -> str | None:
    if platform.system() != "Linux":
        return "its bubblewrap read-only boundary runs on Linux only"
    from lu_machinery.review.isolation import ReviewIsolationError, _resolve_fixed_system_executable

    try:
        bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    except ReviewIsolationError:
        return "bubblewrap (bwrap) is not installed, so its read-only boundary cannot start"
    if require_overlay and not supports_overlay(bwrap):
        return "bubblewrap 0.10 or later is required (--overlay-src)"
    return None


def supports_overlay(bwrap: Path) -> bool:
    """Probe the native boundary's required overlay option on the resolved system binary."""
    usage = subprocess.run([str(bwrap), "--help"], capture_output=True, text=True, timeout=30, check=False,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                           stdin=subprocess.DEVNULL)
    return "--overlay-src" in usage.stdout + usage.stderr


def scratch(task_id: str) -> Path:
    """The task's private scratch; the launcher creates it and the worker removes whatever remains."""
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError("agy read-only: the task id is unsafe as a scratch name")
    return ensure_scratch_root() / f"agy-read-only-{task_id}"


def log_file(task_id: str) -> Path:
    return scratch(task_id) / "runtime" / "logs" / "agy.log"


def receipt_file(final_file: Path) -> Path:
    return final_file.with_suffix(RECEIPT_SUFFIX)


def tool_results_file(final_file: Path) -> Path:
    """Private export of saved tool bodies, beside the task result and outside the scratch."""
    return final_file.with_suffix(".tool-results.json")


def _tool_results_from_receipt(receipt: Path) -> Path:
    suffix = ".sandbox.json"
    if not receipt.name.endswith(suffix):
        raise ValueError("agy tool results: receipt name is not the boundary receipt")
    return receipt.with_name(receipt.name[: -len(suffix)] + ".tool-results.json")


def launcher(spec, agy_argv: list[str]) -> list[str]:
    """The argv of every read-only AGY launch: this boundary, which runs ``agy_argv`` inside it."""
    interpreter = configured_interpreter() or Path(sys.executable)
    argv = [
        str(interpreter), "-I", "-c", _BOOTSTRAP, str(machinery_path("dispatcher/agy_sandbox.py").parent.parent.parent),
        "--task-id", spec.task_id, "--worktree", str(spec.worktree), "--scratch", str(scratch(spec.task_id)),
        "--receipt", str(receipt_file(spec.final_file)), "--task-artifacts",
    ]
    if getattr(spec, "agy_account", None) not in (None, DEFAULT_AGY_ACCOUNT):
        # Account a keeps today's argv; another account's login is copied into the private home instead.
        argv += ["--agy-account", spec.agy_account]
    for item in _inputs_from_spec(spec):
        argv += ["--input", item["path"], "--input-sha256", item["sha256"]]
    argv += ["--", *agy_argv]
    return argv


# A native AGY write on a bound account (agy_accounts.py) keeps the worker's own HOME, network, git and gh
# (NO-WORKER-SANDBOX-1115) and changes one thing: AGY runs in a mount namespace whose
# ``$HOME/.gemini/antigravity-cli`` is the account's own AGY state directory, bound from the descriptor
# ``agy_accounts.open_agy_account_state`` checked, and whose view of the account's home is an empty read-only
# tmpfs. Its PID namespace and procfs are private, so no outside process's ``/proc/<pid>/root`` shows the
# unprojected tree. AGY replaces its token by a new file on refresh, so the whole state directory is bound
# (a file bind would refuse that rename) and a refresh lands in the account's own login. The namespace shows
# root's files as the overflow user, so the host binding and fleet selector the worker publishes through are
# projected as checked read-only copies (:func:`_host_projections`).
_ACCOUNT_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    f"from {_PACKAGE}.dispatcher.agy_sandbox import account_main; raise SystemExit(account_main(sys.argv[2:]))"
)
# The namespace's first process: it checks the projection, then becomes AGY. Arguments: the projected state
# directory, the device and inode it must have, the paths that must be absent, ``--``, then AGY's argv.
_ACCOUNT_CANARY = """\
import os, sys
args = sys.argv[1:]
split = args.index("--")
target, device, inode, hidden, command = args[0], int(args[1]), int(args[2]), args[3:split], args[split + 1:]
def present(path):
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True
try:
    info = os.stat(target)
    projected = (info.st_dev, info.st_ino) == (device, inode)
except OSError:
    projected = False
failed = ([] if projected else ["projection"]) + (["visible"] if any(present(path) for path in hidden) else [])
if failed or not command:
    sys.stderr.write("agy_account_write_refused: canary " + ",".join(failed or ["command"]) + "\\n")
    sys.exit(125)
sys.stderr.write("agy_account_projection: verified\\n")
sys.stderr.flush()
os.execvp(command[0], command)
"""


def account_write_launcher(spec, agy_argv: list[str]) -> list[str]:
    """The argv of a native AGY write on a bound account: :func:`account_main`, which runs ``agy_argv``.

    Every check runs at launch, in the launched process (:func:`account_main`); this builds no state.
    """
    interpreter = configured_interpreter() or Path(sys.executable)
    argv = [
        str(interpreter), "-I", "-c", _ACCOUNT_BOOTSTRAP, str(machinery_path("dispatcher/agy_sandbox.py").parent.parent.parent),
        "--agy-account", spec.agy_account,
    ]
    if getattr(spec, "worktree", None) is not None:
        argv += ["--worktree", str(spec.worktree)]
    argv += ["--", *agy_argv]
    return argv


def account_unavailable() -> str | None:
    """Why this host cannot project a bound account's AGY state into a native write, or None."""
    if (reason := _unavailable(require_overlay=False)) is not None:
        return reason
    from lu_machinery.review.isolation import _resolve_fixed_system_executable

    bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    usage = subprocess.run([str(bwrap), "--help"], capture_output=True, text=True, timeout=30, check=False,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                           stdin=subprocess.DEVNULL)
    return None if "--bind-fd" in usage.stdout + usage.stderr else "bubblewrap 0.8 or later is required (--bind-fd)"


def _data_descriptor(data: bytes) -> int:
    """An anonymous file holding ``data`` from its start, for one bwrap ``--ro-bind-data``."""
    descriptor = os.memfd_create("agy-account-projection", os.MFD_CLOEXEC)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view):]
        os.lseek(descriptor, 0, os.SEEK_SET)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


# Top-level system roots that must never be replaced by a private empty tmpfs overlay.
_UNOVERLAYABLE_DIRS = frozenset({
    Path("/"), Path("/bin"), Path("/boot"), Path("/dev"), Path("/etc"), Path("/home"),
    Path("/lib"), Path("/lib32"), Path("/lib64"), Path("/media"), Path("/mnt"), Path("/opt"),
    Path("/proc"), Path("/root"), Path("/run"), Path("/sbin"), Path("/srv"), Path("/sys"),
    Path("/tmp"), Path("/usr"), Path("/var"), Path("/var/lib"), Path("/var/log"),
    Path("/var/run"), Path("/var/tmp"),
})
_UNOVERLAYABLE_TREES = (Path("/proc"), Path("/sys"), Path("/dev"))


def _is_unoverlayable_dir(directory: Path) -> bool:
    """True when ``directory`` is a system root or virtual kernel filesystem that cannot be overmounted."""
    return directory in _UNOVERLAYABLE_DIRS or any(directory.is_relative_to(root) for root in _UNOVERLAYABLE_TREES)


def _expand_path_variants(path: Path) -> tuple[Path, ...]:
    """Return deduplicated absolute lexical and resolved forms of ``path`` for symlink-safe overlap checks."""
    variants: list[Path] = []
    if path.is_absolute():
        variants.append(path)
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = None
    if resolved is not None and resolved.is_absolute() and resolved not in variants:
        variants.append(resolved)
    return tuple(variants)


def _paths_overlap(first: Path, second: Path) -> bool:
    """True when ``first`` and ``second`` are equal or either is a descendant of the other."""
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


def _masks_path(overlay: Path, target: Path) -> bool:
    """True when mounting a private tmpfs at ``overlay`` would hide ``target``."""
    return target == overlay or target.is_relative_to(overlay)


def _worktree_git_dirs(worktree: Path) -> tuple[Path, ...]:
    """Discover ``.git``, linked worktree ``gitdir``, and shared ``commondir`` without spawning git."""
    found: list[Path] = []

    def _add(candidate: Path) -> None:
        for variant in _expand_path_variants(candidate):
            if variant not in found:
                found.append(variant)

    for root in _expand_path_variants(worktree):
        for ancestor in (root, *root.parents):
            dot_git = ancestor / ".git"
            try:
                st = os.lstat(dot_git)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                _add(dot_git)
            elif stat.S_ISREG(st.st_mode):
                _add(dot_git)
                try:
                    raw_lines = dot_git.read_bytes()[:4096].decode("utf-8", errors="strict").splitlines()
                except (OSError, UnicodeDecodeError):
                    break
                if raw_lines and raw_lines[0].startswith("gitdir:"):
                    target_str = raw_lines[0].removeprefix("gitdir:").strip()
                    if target_str:
                        git_dir = Path(target_str)
                        if not git_dir.is_absolute():
                            git_dir = ancestor / git_dir
                        _add(git_dir)
                        common_file = git_dir / "commondir"
                        try:
                            common_lines = common_file.read_bytes()[:4096].decode("utf-8", errors="strict").splitlines()
                        except (OSError, UnicodeDecodeError):
                            common_lines = []
                        if common_lines and common_lines[0].strip():
                            common = Path(common_lines[0].strip())
                            if not common.is_absolute():
                                common = git_dir / common
                            _add(common)
            break
    return tuple(found)


def _command_flag_paths(command: list[str], flag: str, *, base_dir: Path) -> list[Path]:
    """Extract path values passed via ``--flag VALUE`` or ``--flag=VALUE`` before ``--``."""
    paths: list[Path] = []
    index = 0
    while index < len(command):
        arg = command[index]
        if arg == "--":
            break
        value: str | None = None
        if arg == flag and index + 1 < len(command):
            value = command[index + 1]
            index += 2
        elif arg.startswith(f"{flag}="):
            value = arg.split("=", 1)[1]
            index += 1
        else:
            index += 1
            continue
        if value:
            candidate = Path(value)
            paths.append(candidate if candidate.is_absolute() else (base_dir / candidate))
    return paths


def _binding_repo_roots(raw_binding: Mapping[str, object]) -> tuple[Path, ...]:
    """Extract validated repository checkout paths declared on a ``machinery.host.v1`` binding, if any."""
    if "repos" not in raw_binding:
        return ()
    raw_repos = raw_binding["repos"]
    if not isinstance(raw_repos, dict):
        raise host_context.HostContextError("invalid_schema", "repos must be an object")
    roots: list[Path] = []
    for value in raw_repos.values():
        roots.append(host_context._path(value, "repos path"))
    return tuple(roots)


def _validated_explicit_binding(
    env: Mapping[str, str],
) -> tuple[Path, Path, bytes, Path | None, Path | None, tuple[Path, ...]]:
    """Validate and read caller-selected ``LU_HOST_CONTEXT`` under ``host_context``'s own override checks.

    Returns ``(explicit_path, resolved_path, raw_bytes, config_dir, state_root, repo_roots)``.
    Raises :class:`Refused` with ``host_binding_unprojectable: <code>`` on any trust or schema failure.
    """
    try:
        explicit_ctx = host_context._path(env[host_context.CONTEXT_ENV], host_context.CONTEXT_ENV)
        explicit_bytes = host_context._read_bytes(explicit_ctx, override=True)
        raw_binding = host_context._decode(explicit_bytes)
        if not isinstance(raw_binding, dict):
            raise host_context.HostContextError("invalid_schema", "host context must be a JSON object")
        schema = raw_binding.get("schema")
        binding_config_dir: Path | None = None
        binding_state_root: Path | None = None
        binding_repo_roots: tuple[Path, ...] = ()
        if schema == host_context.SCHEMA:
            if "config_dir" in raw_binding:
                binding_config_dir = host_context._path(raw_binding["config_dir"], "config_dir")
            if "state_root" in raw_binding:
                binding_state_root = host_context._path(raw_binding["state_root"], "state_root")
            binding_repo_roots = _binding_repo_roots(raw_binding)
        elif schema == host_context._SANDBOX_STATE_SCHEMA:
            row = host_context._sandbox_state_row(raw_binding, override=True)
            binding_state_root = host_context._path(row["state_root"], "state_root")
            if "config_dir" in row:
                binding_config_dir = host_context._path(row["config_dir"], "config_dir")
        else:
            raise host_context.HostContextError("invalid_schema", "unrecognized host context schema")
    except host_context.HostContextError as exc:
        raise Refused(f"host_binding_unprojectable: {exc.code}") from None
    try:
        resolved_ctx = explicit_ctx.resolve(strict=True)
    except (OSError, RuntimeError):
        raise Refused("host_binding_unprojectable: unreadable_context") from None
    return explicit_ctx, resolved_ctx, explicit_bytes, binding_config_dir, binding_state_root, binding_repo_roots


def _validated_override_files(
    env: Mapping[str, str],
    *,
    excluded_files: tuple[Path, ...] = (),
) -> tuple[Path, tuple[tuple[str, bytes], ...]] | None:
    """Resolve and validate the effective runtime config override directory and its regular files.

    Implicit default resolution (neither ``LU_CONFIG_DIR`` nor ``LU_HOST_CONTEXT`` set) delegates to
    ``config_layer.default_override_files()`` (root-owned directory and ancestors, skipping dotfiles).
    Explicit ``LU_CONFIG_DIR`` or ``LU_HOST_CONTEXT``-selected override directories run the same
    ``config_layer.loader`` directory-trust, filename, and ``O_NOFOLLOW`` file-read checks so implicit
    and explicit override directories are validated identically before any overlay is built.

    ``excluded_files`` names already-validated projected files (the Fleet selector and any physical
    explicit host binding). When one lives directly in ``resolved_dir`` or beneath a subdirectory of
    ``resolved_dir``, its top-level entry is verified non-symlink (``S_ISREG`` / ``S_ISDIR``) and skipped
    by the override-file scan so its authoritative reader's validated bytes populate the overlay while
    every unrelated non-hidden entry still passes ``_read_file_below()``.
    """
    from lu_machinery.config_layer import CONFIG_DIR_ENV, default_override_files
    from lu_machinery.config_layer.loader import (
        _check_directory_trust,
        _read_file_below,
        _validate_filename,
        resolve_override_dir,
    )

    if not env.get(CONFIG_DIR_ENV) and host_context.CONTEXT_ENV not in env:
        return default_override_files()
    resolved_dir, allow_user = resolve_override_dir(env=env)
    if resolved_dir is None:
        return None
    dir_fd = _check_directory_trust(
        resolved_dir,
        allow_current_user=allow_user,
        check_ancestors=not allow_user,
        label=str(resolved_dir),
    )
    excluded_file_names: set[str] = set()
    excluded_subdir_names: set[str] = set()
    for path in excluded_files:
        if path.parent == resolved_dir:
            excluded_file_names.add(path.name)
        elif path.parent.is_relative_to(resolved_dir):
            excluded_subdir_names.add(path.parent.relative_to(resolved_dir).parts[0])
    try:
        entries: list[tuple[str, bytes]] = []
        for entry_name in sorted(os.listdir(dir_fd)):
            if entry_name.startswith("."):
                continue
            _validate_filename(entry_name)
            if entry_name in excluded_subdir_names:
                try:
                    entry_st = os.lstat(entry_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(entry_st.st_mode):
                    continue
            if entry_name in excluded_file_names:
                try:
                    entry_st = os.lstat(entry_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(entry_st.st_mode):
                    continue
            raw = _read_file_below(dir_fd, resolved_dir, entry_name, allow_current_user=allow_user)
            if raw is not None:
                entries.append((entry_name, raw))
        return resolved_dir, tuple(entries)
    finally:
        os.close(dir_fd)


def _plan_host_projections(env: Mapping[str, str]) -> tuple[list[str], list[int], tuple[Path, ...]]:
    """Project the validated host binding, selector, explicit placement settings and config overrides.

    Unprivileged bwrap maps only the user's own ID, so inside the namespace root's files belong to the overflow
    user and every reader that trusts root refuses them: the worker could not push, publish, dispatch or message.
    Every validated source — default or explicit host binding, Fleet selector, and default or explicit config
    override directory — is resolved and validated here, outside, under its production reader's own checks before
    any overlay is built, and bound read-only from an anonymous memfd onto a private ``0555`` tmpfs remounted
    read-only (never directly onto a host directory dentry, so a host-side atomic replace cannot detach the
    mount via Linux VFS ``detach_mounts()`` or swap ownership/content underneath the worker, #2518).
    No host sibling bind (``--dev-bind``, ``--dev-bind-try``, ``--symlink``) is emitted anywhere at or below
    the effective config directory, host-binding directory, or selector directory: anything not validated is
    simply absent. Any overlap that cannot be projected safely is refused fail-closed with a typed reason.
    """
    from lu_machinery.common.git_credentials import (
        SELECTOR_ENV,
        SelectorError,
        private_registry_projection,
        trusted_selector_bytes,
    )
    from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigLayerError
    from lu_machinery.dispatcher import placement

    # 1. Validate every source before building any overlay or allocating any memfd.
    selector: Path | None = None
    selector_bytes: bytes | None = None
    if env.get(SELECTOR_ENV):
        try:
            selector, selector_bytes = trusted_selector_bytes(env)
        except (SelectorError, OSError):
            raise Refused("fleet_selector_unprojectable") from None
        if not selector.is_absolute() or ".." in selector.parts or _is_unoverlayable_dir(selector.parent):
            raise Refused("fleet_selector_unprojectable")

    is_explicit_binding = host_context.CONTEXT_ENV in env
    binding_target: Path | None = None
    binding_bytes: bytes | None = None
    binding_config_dir: Path | None = None
    binding_state_root: Path | None = None
    binding_repo_roots: tuple[Path, ...] = ()
    if not is_explicit_binding:
        try:
            binding_bytes = host_context.default_binding_bytes()
        except host_context.HostContextError as exc:
            raise Refused(f"host_binding_unprojectable: {exc.code}") from None
        if binding_bytes is not None:
            binding_target = host_context.DEFAULT_PATH
            if (
                not binding_target.is_absolute()
                or ".." in binding_target.parts
                or _is_unoverlayable_dir(binding_target.parent)
            ):
                raise Refused("host_binding_unprojectable: invalid_parent")
            try:
                raw_binding = host_context._decode(binding_bytes)
                if isinstance(raw_binding, dict):
                    if "config_dir" in raw_binding:
                        binding_config_dir = host_context._path(raw_binding["config_dir"], "config_dir")
                    if "state_root" in raw_binding:
                        binding_state_root = host_context._path(raw_binding["state_root"], "state_root")
                    binding_repo_roots = _binding_repo_roots(raw_binding)
            except host_context.HostContextError as exc:
                raise Refused(f"host_binding_unprojectable: {exc.code}") from None
    else:
        (
            explicit_ctx,
            resolved_explicit_ctx,
            explicit_bytes,
            binding_config_dir,
            binding_state_root,
            binding_repo_roots,
        ) = _validated_explicit_binding(env)
        if resolved_explicit_ctx != explicit_ctx:
            raise Refused("host_binding_unprojectable: symlink_ancestor")
        if (
            not explicit_ctx.is_absolute()
            or ".." in explicit_ctx.parts
            or _is_unoverlayable_dir(explicit_ctx.parent)
        ):
            raise Refused("host_binding_unprojectable: invalid_parent")
        binding_target = explicit_ctx
        binding_bytes = explicit_bytes

    excluded_config_files: list[Path] = []
    if selector is not None:
        excluded_config_files.append(selector)
    if is_explicit_binding and binding_target is not None:
        excluded_config_files.append(binding_target)

    placement_target: Path | None = None
    if location := env.get(placement.SETTINGS_ENV):
        placement_target = Path(location)
        try:
            if (not placement_target.is_absolute() or ".." in placement_target.parts
                    or _is_unoverlayable_dir(placement_target.parent)
                    or placement_target.resolve(strict=True) != placement_target
                    or placement_target in (selector, binding_target)):
                raise Refused("placement_settings_invalid")
            _, placement_bytes = placement.PlacementConfiguration.validated_source(location)
        except (OSError, RuntimeError, ValueError):
            raise Refused("placement_settings_invalid") from None
        excluded_config_files.append(placement_target)

    is_explicit_config = bool(env.get(CONFIG_DIR_ENV)) or is_explicit_binding
    config_dir: Path | None = None
    config_entries: tuple[tuple[str, bytes], ...] = ()
    try:
        config_projection = _validated_override_files(env, excluded_files=tuple(excluded_config_files))
    except ConfigLayerError as exc:
        raise Refused(f"config_override_unprojectable: {exc.code}") from None
    except OSError:
        raise Refused("config_override_unprojectable: unreadable_config_dir") from None
    if config_projection is not None:
        config_dir, config_entries = config_projection
        if not config_dir.is_absolute() or ".." in config_dir.parts or _is_unoverlayable_dir(config_dir):
            raise Refused("config_override_unprojectable: invalid_config_dir")
        if (
            config_dir == host_context.DEFAULT_PATH
            or host_context.DEFAULT_PATH.is_relative_to(config_dir)
            or (
                not is_explicit_binding
                and binding_target is not None
                and (binding_target == config_dir or binding_target.is_relative_to(config_dir))
            )
        ):
            raise Refused("config_override_unprojectable: invalid_config_dir")
        if binding_config_dir is not None and config_dir != binding_config_dir:
            raise Refused("config_override_unprojectable: config_dir_conflict")
        if (
            not is_explicit_config
            and selector is not None
            and selector.parent != config_dir
            and selector.parent.is_relative_to(config_dir)
            and not selector.parent.relative_to(config_dir).parts[0].startswith(".")
        ):
            # Matches config_layer.default_override_files() (loader.py), which scans all non-hidden entries
            # in the implicit default override directory and rejects non-regular entries.
            raise Refused("config_override_unprojectable: non_regular_override_file")

    # 2. Assemble overlays (directory -> (validated_files, error_code)) and reject unsafe overlaps.
    overlays: dict[Path, tuple[dict[str, bytes], str]] = {}
    env_vars: list[tuple[str, str]] = []

    if selector is not None and selector_bytes is not None:
        overlays[selector.parent] = ({selector.name: selector_bytes}, "fleet_selector_unprojectable")

    if binding_target is not None and binding_bytes is not None:
        if binding_target.parent in overlays:
            files, _ = overlays[binding_target.parent]
            if binding_target.name in files:
                raise Refused("host_binding_unprojectable: path_collision")
            files[binding_target.name] = binding_bytes
        else:
            overlays[binding_target.parent] = (
                {binding_target.name: binding_bytes},
                "host_binding_unprojectable: overlay_conflict",
            )
        env_vars.append((host_context.CONTEXT_ENV, str(binding_target)))

    if config_dir is not None:
        # When the selector or explicit binding is co-located directly inside config_dir (accepted by both
        # host readers), combine validated config entries with the authoritative validated bytes.
        merged = dict(config_entries)
        # Bound writers run publication checks here. Generic read-only workers never receive this file.
        try:
            registry = private_registry_projection(config_dir)
        except (ValueError, OSError):
            raise Refused("config_override_unprojectable: private_registry") from None
        if registry.keys() & overlays.get(config_dir, ({}, ""))[0].keys():
            raise Refused("config_override_unprojectable: path_collision")
        merged.update(registry)
        if config_dir in overlays:
            merged.update(overlays[config_dir][0])
        overlays[config_dir] = (merged, "config_override_unprojectable: overlay_conflict")
        env_vars.append((CONFIG_DIR_ENV, str(config_dir)))

    # Never mask a new host tree for placement. Outside these overlays the ordinary reader
    # still sees the configured file and checks it on every dispatch.
    if placement_target is not None and any(placement_target.is_relative_to(root) for root in overlays):
        files, _ = overlays.setdefault(placement_target.parent, ({}, "placement_settings_invalid"))
        files[placement_target.name] = placement_bytes

    if not overlays:
        return [], [], ()

    overlay_variants: list[Path] = [
        variant for directory in overlays for variant in _expand_path_variants(directory)
    ]

    protected_state_paths: list[Path] = []
    if binding_state_root is not None:
        protected_state_paths.extend(_expand_path_variants(binding_state_root))
    for state_var in (
        "LU_STATE_ROOT",
        "LEARN_UKRAINIAN_STATE_ROOT",
        "LEARN_UKRAINIAN_BATCH_STATE_DIR",
        "FLEET_COMMS_ROOT",
        "LU_TASKS_DIR",
    ):
        raw_state = env.get(state_var)
        if raw_state:
            candidate_state = Path(raw_state)
            if candidate_state.is_absolute():
                protected_state_paths.extend(_expand_path_variants(candidate_state))
    if any(
        _paths_overlap(directory, state_path)
        for state_path in protected_state_paths
        for directory in overlay_variants
    ):
        raise Refused("host_projection_overlaps_state_root")

    protected_worktree_paths: list[Path] = [
        variant for root in binding_repo_roots for variant in _expand_path_variants(root)
    ]
    protected_git_paths: list[Path] = []
    for wt_var in (
        "LU_PLACED_WORKTREE",
        "LU_PRODUCT_ROOT",
        "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT",
        "LU_PRIMARY_REPO_ROOT",
        "GIT_WORK_TREE",
    ):
        raw_wt = env.get(wt_var)
        if raw_wt:
            candidate_wt = Path(raw_wt)
            if candidate_wt.is_absolute():
                protected_worktree_paths.extend(_expand_path_variants(candidate_wt))
                if wt_var in ("LU_PLACED_WORKTREE", "GIT_WORK_TREE"):
                    protected_git_paths.extend(_worktree_git_dirs(candidate_wt))
    for git_var in ("GIT_DIR", "GIT_COMMON_DIR"):
        raw_git = env.get(git_var)
        if raw_git:
            candidate_git = Path(raw_git)
            if candidate_git.is_absolute():
                protected_git_paths.extend(_expand_path_variants(candidate_git))
    if any(
        _paths_overlap(directory, wt_path)
        for wt_path in protected_worktree_paths
        for directory in overlay_variants
    ):
        raise Refused("host_projection_overlaps_worktree")
    if any(
        _paths_overlap(directory, git_path)
        for git_path in protected_git_paths
        for directory in overlay_variants
    ):
        raise Refused("host_projection_overlaps_git_dir")

    protected_runtime_paths: list[Path] = []
    for rt_var in ("TMPDIR", "LU_TASK_SCRATCH"):
        raw_rt = env.get(rt_var)
        if raw_rt:
            candidate_rt = Path(raw_rt)
            if candidate_rt.is_absolute():
                protected_runtime_paths.extend(_expand_path_variants(candidate_rt))
    if any(
        _masks_path(directory, rt_path)
        for rt_path in protected_runtime_paths
        for directory in overlay_variants
    ):
        raise Refused("host_projection_overlaps_runtime")

    # Mount parent directories before child directories so child mountpoints are created while parents are RW.
    ordered = sorted(overlays, key=lambda directory: (len(directory.parts), str(directory)))
    for directory in ordered:
        files, error_code = overlays[directory]
        descendant_roots = {
            other.relative_to(directory).parts[0]
            for other in overlays
            if other != directory and other.is_relative_to(directory)
        }
        if descendant_roots & files.keys():
            raise Refused(error_code)

    # 3. Emit private tmpfs + memfd --ro-bind-data mounts (zero host sibling binds), then --remount-ro deepest first.
    argv: list[str] = []
    descriptors: list[int] = []
    created_dirs: set[Path] = set()
    try:
        for directory in ordered:
            files, _ = overlays[directory]
            ancestors = [other for other in ordered if other != directory and directory.is_relative_to(other)]
            if ancestors:
                nearest_parent = ancestors[-1]
                cursor = nearest_parent
                for part in directory.relative_to(nearest_parent).parts[:-1]:
                    cursor = cursor / part
                    if cursor not in overlays and cursor not in created_dirs:
                        argv += ["--perms", "0555", "--dir", str(cursor)]
                        created_dirs.add(cursor)
            argv += ["--perms", "0555", "--tmpfs", str(directory)]
            for name, payload in sorted(files.items()):
                descriptors.append(_data_descriptor(payload))
                argv += ["--perms", "0444", "--ro-bind-data", str(descriptors[-1]), str(directory / name)]
        # Remount deepest first after all child mountpoints exist; --remount-ro does not recurse.
        for directory in reversed(ordered):
            argv += ["--remount-ro", str(directory)]
        for key, value in env_vars:
            argv += ["--setenv", key, value]
    except BaseException:
        for descriptor in descriptors:
            os.close(descriptor)
        raise
    return argv, descriptors, tuple(ordered)


def _host_projections(env: Mapping[str, str]) -> tuple[list[str], list[int]]:
    """bwrap arguments showing validated host binding, selector, and config overrides as private read-only copies.

    See :func:`_plan_host_projections` for validation and fail-closed overlap semantics. Raises ``Refused``.
    """
    argv, descriptors, _ = _plan_host_projections(env)
    return argv, descriptors


def _reject_account_projection_overlaps(
    overlay_dirs: tuple[Path, ...],
    *,
    account_home: Path,
    real_home: Path,
    target: Path,
    real_target: Path,
    interpreter: Path,
    worktrees: tuple[Path, ...] = (),
    git_dirs: tuple[Path, ...] = (),
    runtime_paths: tuple[Path, ...] = (),
) -> None:
    """Refuse any host-projection tmpfs that overlaps launcher binds, the dispatched worktree, git dirs, or runtime."""
    home_variants = tuple(dict.fromkeys((*_expand_path_variants(account_home), *_expand_path_variants(real_home))))
    target_variants = tuple(dict.fromkeys((*_expand_path_variants(target), *_expand_path_variants(real_target))))
    worktree_variants = tuple(dict.fromkeys(v for wt in worktrees for v in _expand_path_variants(wt)))
    git_variants = tuple(dict.fromkeys(v for gd in git_dirs for v in _expand_path_variants(gd)))
    runtime_variants = tuple(
        dict.fromkeys(v for rt in (interpreter, *runtime_paths) for v in _expand_path_variants(rt))
    )
    for overlay in overlay_dirs:
        overlay_variants = _expand_path_variants(overlay) or (overlay,)
        for directory in overlay_variants:
            if any(_paths_overlap(directory, home) for home in home_variants):
                raise Refused("host_projection_overlaps_account_home")
            if any(_paths_overlap(directory, agy_dir) for agy_dir in target_variants):
                raise Refused("host_projection_overlaps_agy_state")
            if any(_paths_overlap(directory, wt) for wt in worktree_variants):
                raise Refused("host_projection_overlaps_worktree")
            if any(_paths_overlap(directory, gd) for gd in git_variants):
                raise Refused("host_projection_overlaps_git_dir")
            if any(_masks_path(directory, rt) for rt in runtime_variants):
                raise Refused("host_projection_overlaps_runtime")


def _account_slot_args(env: Mapping[str, str], protected: tuple[Path, ...]) -> list[str]:
    """Pin only the host-validated ticket directories and locks under a private read-only pool root."""
    from lu_machinery.common import test_slots

    if not env.get(test_slots.TASK_ENV):
        return []
    try:
        if not test_slots.enabled(env):
            return []
        target = test_slots._default_pool()
        selected = test_slots.pool_dir(env)
        if any(_paths_overlap(pool, directory) for directory in protected
               for path in (selected, target) for pool in _expand_path_variants(path)):
            raise Refused("test_slots_pool_overlap")
        entries, settings = test_slots.prepare_launcher_pool(env)
        if entries[0].parent != target:
            test_slots._ensure_default_pool_mountpoint()
    except test_slots.SlotError as exc:
        raise Refused(f"test_slots_{exc.reason}") from None
    args = ["--perms", "0700", "--tmpfs", str(target)]
    for path in entries:
        args += ["--ro-bind" if path.name in test_slots.READONLY_POOL_ENTRIES else "--bind", str(path), str(target / path.name)]
    if entries[0].parent != target and any(path.name in test_slots.READONLY_POOL_ENTRIES for path in entries):
        # The account view inherits a writable root. Hide the original pool after pinning its entries.
        args += ["--tmpfs", str(entries[0].parent), "--remount-ro", str(entries[0].parent)]
    args += [
        "--remount-ro", str(target),
        "--unsetenv", test_slots.DIR_ENV,
        "--unsetenv", test_slots.SCRATCH_ROOT_ENV,
        "--unsetenv", test_slots.PRIORITY_ENV,
    ]
    for name, value in settings.items():
        args += ["--setenv", name, value]
    return args


def _account_argv(
    label: str,
    command: list[str],
    env: Mapping[str, str],
    *,
    worktree: Path | None = None,
    cwd: Path | None = None,
) -> tuple[list[str], list[int]]:
    """The bwrap argv that projects ``label``'s AGY state over ``$HOME``'s, and the descriptors it binds.

    Refuses (``AgyAccountRefused``/``Refused``) before anything starts. The caller owns the descriptors.
    """
    from lu_machinery.agent_runtime.agy_accounts import (
        AMBIENT_AUTH_ENV,
        LOGIN_PARTS,
        AgyAccountRefused,
        agy_account_home,
        default_agy_home,
        open_agy_account_state,
    )
    from lu_machinery.review.isolation import _resolve_fixed_system_executable

    if not command:
        raise Refused("no AGY command")
    if any(env.get(name) for name in AMBIENT_AUTH_ENV):
        raise AgyAccountRefused("agy_account_ambient_conflict")
    if (reason := account_unavailable()) is not None:
        raise Refused(reason)
    account_home = agy_account_home(label, env)
    target = default_agy_home(env).joinpath(*LOGIN_PARTS[:-1])
    real_home, real_target = Path(os.path.realpath(account_home)), Path(os.path.realpath(target))
    # The mask over the account's home must neither hide the projection nor sit inside it.
    if real_home.is_relative_to(real_target) or real_target.is_relative_to(real_home):
        raise AgyAccountRefused("agy_account_home_overlaps_state")
    bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    state = open_agy_account_state(label, env)
    descriptors = [state]
    try:
        info = os.fstat(state)
        # Where the account's state really is: absent inside, like its home as bound and as resolved.
        real_state = os.readlink(f"/proc/self/fd/{state}")
        hidden = list(dict.fromkeys([str(account_home / LOGIN_PARTS[0]), str(real_home / LOGIN_PARTS[0]), real_state]))
        interpreter = os.path.realpath(sys.executable)
        projections, data, overlay_dirs = _plan_host_projections(env)
        descriptors += data

        effective_cwd = cwd if cwd is not None else Path.cwd()
        worktrees: list[Path] = []
        if worktree is not None:
            worktrees.append(worktree if worktree.is_absolute() else (effective_cwd / worktree))
        worktrees.append(effective_cwd)
        worktrees.extend(_command_flag_paths(command, "--add-dir", base_dir=effective_cwd))
        if placed_wt := env.get("LU_PLACED_WORKTREE"):
            candidate_wt = Path(placed_wt)
            if candidate_wt.is_absolute():
                worktrees.append(candidate_wt)

        git_dirs: list[Path] = []
        for wt in worktrees:
            for gd in _worktree_git_dirs(wt):
                if gd not in git_dirs:
                    git_dirs.append(gd)

        runtime_paths: list[Path] = [Path(sys.executable), Path(__file__).resolve().parents[2]]
        runtime_paths.extend(_command_flag_paths(command, "--log-file", base_dir=effective_cwd))
        cmd_candidate = Path(command[0])
        if cmd_candidate.is_absolute():
            runtime_paths.append(cmd_candidate)
        elif found_cmd := shutil.which(command[0], path=env.get("PATH")):
            runtime_paths.append(Path(found_cmd))

        _reject_account_projection_overlaps(
            overlay_dirs,
            account_home=account_home,
            real_home=real_home,
            target=target,
            real_target=real_target,
            interpreter=Path(interpreter),
            worktrees=tuple(worktrees),
            git_dirs=tuple(git_dirs),
            runtime_paths=tuple(runtime_paths),
        )
        slots = _account_slot_args(env, (*overlay_dirs, real_home, real_target))
        argv = [
            str(bwrap), "--dev-bind", "/", "/", *projections, *slots,
            "--bind-fd", str(state), str(target),
            "--tmpfs", str(account_home), "--remount-ro", str(account_home),
            "--unshare-pid", "--proc", "/proc", "--die-with-parent",
            "--", interpreter, "-I", "-S", "-c", _ACCOUNT_CANARY,
            str(target), str(info.st_dev), str(info.st_ino), *hidden, "--", *command,
        ]
    except BaseException:
        for descriptor in descriptors:
            os.close(descriptor)
        raise
    return argv, descriptors


def _bound_account(raw: str) -> str:
    try:
        label = resolve_agy_account_label(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("unknown AGY account") from None
    if label == DEFAULT_AGY_ACCOUNT:
        raise argparse.ArgumentTypeError("expected a bound AGY account")
    return label


def account_main(argv: list[str]) -> int:
    """Run AGY on a bound account inside its state projection (:data:`_ACCOUNT_CANARY`); refuse with 125 otherwise."""
    parser = argparse.ArgumentParser(
        prog="lu_machinery.dispatcher.agy_sandbox account",
        description="Run a native AGY write on a bound AGY account with that account's state projected over\n"
                    "$HOME/.gemini/antigravity-cli. Internal launcher returned by providers/agy.py; not run by hand.",
        epilog=f"Outputs: AGY's stdout and stderr. Exit codes: AGY's status, or {REFUSED} when the projection refuses.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--agy-account", required=True, type=_bound_account,
                        help="The bound AGY account (agy_accounts.json) whose state AGY runs on")
    parser.add_argument("--worktree", default=None,
                        help="The dispatched worktree path that host projections must never shadow")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    from lu_machinery.agent_runtime.agy_accounts import ACCOUNTS_FILE_ENV, AgyAccountRefused
    from lu_machinery.common import test_slots
    from lu_machinery.dispatcher import ownership, write_boundary

    try:
        worktree = Path(args.worktree) if args.worktree else None
        bwrap_argv, descriptors = _account_argv(args.agy_account, command, os.environ, worktree=worktree)
    except AgyAccountRefused as exc:
        print(f"agy_account_write_refused: {exc.code}", file=sys.stderr)
        return REFUSED
    except (Refused, OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, Refused) else type(exc).__name__
        print(f"agy_account_write_refused: {reason}", file=sys.stderr)
        return REFUSED
    # AGY gets the worker's environment without the binding location or an app-data override.
    env = {name: value for name, value in os.environ.items()
           if name not in (ACCOUNTS_FILE_ENV, "AGY_APP_DATA_DIR", "ANTIGRAVITY_APP_DATA_DIR",
                           write_boundary.BROKER_ENV, write_boundary.AGY_REVIEW_BROKER_ENV,
                           test_slots.PRIORITY_ENV)}
    try:
        if (task := env.get(ownership.TASK_ID_ENV)) and not env.get(ownership.PLACED_WORKTREE_ENV):
            return _account_with_review_broker(task, args.agy_account, worktree, bwrap_argv, descriptors, env)
        if env.get(test_slots.TASK_ENV) and test_slots.enabled(env):
            return _account_with_slots_broker(bwrap_argv, descriptors, env)
        for descriptor in descriptors:
            os.set_inheritable(descriptor, True)
        # bwrap_argv[0] is the fixed system bwrap (_resolve_fixed_system_executable); the rest is built above from
        # checked paths, the descriptors and the dispatcher's own AGY argv. env is the launcher's minimal child_env.
        # nosemgrep: python.lang.security.audit.dangerous-os-exec-audit, python.lang.security.audit.dangerous-os-exec-tainted-env-args
        os.execve(bwrap_argv[0], bwrap_argv, env)
    except (OSError, ValueError, Refused) as exc:
        reason = str(exc) if isinstance(exc, Refused) else type(exc).__name__
        print(f"agy_account_write_refused: {reason}", file=sys.stderr)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    return REFUSED


def _account_with_slots_broker(argv: list[str], descriptors: list[int], env: dict[str, str]) -> int:
    """Keep a minimal read-only host test-slot verification broker running for placed AGY account launches."""
    from tempfile import TemporaryDirectory

    from lu_machinery.dispatcher import write_boundary

    scratch = env.get("LU_TASK_SCRATCH")
    temp_dir = scratch if scratch and Path(scratch).is_absolute() and Path(scratch).is_dir() else None
    process: subprocess.Popen[bytes] | None = None
    cancel_signal: int | None = None

    def cancel(signum, _frame):
        nonlocal cancel_signal
        if cancel_signal is None:
            cancel_signal = signum
            if process is not None:
                process.kill()

    with contextlib.ExitStack() as cleanup:
        for signum in (signal.SIGTERM, signal.SIGINT):
            cleanup.callback(signal.signal, signum, signal.signal(signum, cancel))
        directory = cleanup.enter_context(TemporaryDirectory(prefix="agy-slots-", dir=temp_dir))
        path = Path(directory) / "broker.sock"
        broker = write_boundary._Broker(None, path, slots_verify_only=True)
        cleanup.callback(broker.cleanup)
        # Export on AGY_REVIEW_BROKER_ENV rather than BROKER_ENV: BROKER_ENV signals a read-only
        # write_boundary with full GitHub/Fleet relays and would hijack placed AGY Fleet Comms and
        # publisher reads, whereas dispatcher/cli.py already ignores AGY_REVIEW_BROKER_ENV on placed runs.
        env[write_boundary.AGY_REVIEW_BROKER_ENV] = str(path)
        entry = argv.index("--")
        argv[entry:entry] = ["--ro-bind", directory, directory]
        with broker.state:
            if cancel_signal is not None:
                return 128 + cancel_signal
            process = subprocess.Popen(argv, env=env, pass_fds=tuple(descriptors))  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            if cancel_signal is None:
                broker.agy_process = process
            else:
                process.kill()
        returncode = process.wait()
    return 128 + cancel_signal if cancel_signal is not None else returncode


def _account_with_review_broker(task: str, account: str, worktree: Path | None, argv: list[str],
                                descriptors: list[int], env: dict[str, str]) -> int:
    """Keep the launcher's existing broker transport on the host while bubblewrap runs AGY."""
    from tempfile import TemporaryDirectory

    from lu_machinery.dispatcher import placement, store, write_boundary
    from lu_machinery.telemetry import emit

    record = store.read(task, missing_ok=True)
    if (record is None or record.get("status") not in store.ACTIVE or record.get("settling_at")
            or record.get("agent") != "agy" or record.get("mode") != "workspace-write"
            or record.get("agy_account") != account or not placement.is_local_task(record) or worktree is None
            or record.get("worktree_path") != str(worktree) or not isinstance(nonce := record.get("run_nonce"), str)):
        raise Refused("agy_review_owner_unbound")
    emit.check_traceparent(env, record)
    scratch = env.get("LU_TASK_SCRATCH")
    if not scratch or not Path(scratch).is_absolute():
        raise Refused("agy_review_scratch_unbound")
    process: subprocess.Popen[bytes] | None = None
    cancel_signal: int | None = None

    def cancel(signum, _frame):
        nonlocal cancel_signal
        if cancel_signal is None:
            cancel_signal = signum
            if process is not None:
                # Ending bwrap also ends its PID namespace. Let the launcher reap it and close the broker.
                process.kill()

    with contextlib.ExitStack() as cleanup:
        for signum in (signal.SIGTERM, signal.SIGINT):
            cleanup.callback(signal.signal, signum, signal.signal(signum, cancel))
        directory = cleanup.enter_context(TemporaryDirectory(prefix="agy-review-", dir=scratch))
        path = Path(directory) / "broker.sock"
        broker = write_boundary._Broker(None, path, agy_review=(task, nonce), agy_turn="orchestrator" in record)
        cleanup.callback(broker.cleanup)
        env[write_boundary.AGY_REVIEW_BROKER_ENV] = str(path)
        entry = argv.index("--")
        argv[entry:entry] = ["--ro-bind", directory, directory]
        # Publish only this launch's PID to the broker. Keep cancellation during Popen from admitting a request.
        with broker.state:
            if cancel_signal is not None:
                return 128 + cancel_signal
            process = subprocess.Popen(argv, env=env, pass_fds=tuple(descriptors))  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            if cancel_signal is None:
                broker.agy_process = process
            else:
                process.kill()
        returncode = process.wait()
    return 128 + cancel_signal if cancel_signal is not None else returncode


def bind_inputs(paths: list[str], *, repo_root: Path, keep_bytes: bool = False) -> list[dict]:
    """Check explicit inputs and return the task-record fields. Raises ``ValueError`` before spawn.

    Nothing is skipped: the first path that cannot be mounted refuses the whole set. ``keep_bytes``
    retains the hashed payload for the private scratch copy. The task record never stores it.
    """
    if len(paths) > MAX_INPUTS:
        raise ValueError(f"agy_input_refused: more than {MAX_INPUTS} inputs")
    root, home = repo_root.resolve(), Path.home().resolve()
    items = [_bind_one(index, raw, root, home) for index, raw in enumerate(paths)]
    if not keep_bytes:
        for item in items:
            item.pop("data", None)
    return items


def confirm_inputs(items: list[dict], *, repo_root: Path) -> list[dict]:
    """Re-read every recorded input. A missing file or a new digest refuses the launch."""
    if not items:
        return []
    try:
        fresh = bind_inputs([item["path"] for item in items], repo_root=repo_root, keep_bytes=True)
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    for old, new in zip(items, fresh, strict=True):
        if (old.get("sha256"), old.get("mount")) != (new["sha256"], new["mount"]):
            raise Refused("agy_input_refused: digest changed before start")
    return fresh


def _inputs_from_spec(spec) -> list[dict]:
    raw = getattr(spec, "options", {}).get("inputs")
    if not raw:
        return []
    try:
        items = json_depth.loads(raw, max_depth=512)
    except ValueError as exc:
        raise ValueError("agy_input_refused: input record invalid") from exc
    if not isinstance(items, list) or not all(
        isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("sha256"), str)
        for item in items
    ):
        raise ValueError("agy_input_refused: input record invalid")
    return items


def _under_credential(path: Path, home: Path) -> bool:
    for relative in _HOST_SECRETS:
        secret = home / relative
        candidates = [secret]
        with contextlib.suppress(OSError):
            candidates.append(secret.resolve(strict=True))
        if any(path == item or path.is_relative_to(item) for item in candidates):
            return True
    return False


def _full_host_bindings() -> set[Path]:
    configured = Path(os.environ.get(host_context.CONTEXT_ENV, str(host_context.DEFAULT_PATH)))
    return {configured.resolve(), host_context.DEFAULT_PATH.resolve()}


def read_validated_input(
    raw: str | Path,
    *,
    repo_root: Path | None,
    home: Path | None = None,
    refusal_prefix: str = "agy_input_refused",
) -> tuple[Path, bytes, str]:
    """Validate and read one regular, single-link, size-bounded input file outside credentials and checkout.

    Returns ``(resolved_path, raw_bytes, sha256_hex)`` or raises ``ValueError`` prefixed with ``refusal_prefix``.
    """
    resolved_home = Path.home().resolve() if home is None else home
    resolved_root = None if repo_root is None else repo_root.resolve()
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = Path(os.path.abspath(candidate))
    if candidate.is_symlink():
        raise ValueError(f"{refusal_prefix}: symlink")
    try:
        descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{refusal_prefix}: symlink") from exc
        raise ValueError(f"{refusal_prefix}: not a readable regular file") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{refusal_prefix}: not a regular file")
        if info.st_nlink > 1:
            raise ValueError(f"{refusal_prefix}: hard link")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"{refusal_prefix}: not a readable regular file") from exc
        if resolved != candidate:
            raise ValueError(f"{refusal_prefix}: symlink")
        if resolved in _full_host_bindings():
            raise ValueError(f"{refusal_prefix}: host binding is private")
        if info.st_size > MAX_INPUT_BYTES:
            raise ValueError(f"{refusal_prefix}: larger than {MAX_INPUT_BYTES} bytes")
        if _under_credential(resolved, resolved_home):
            raise ValueError(f"{refusal_prefix}: path is under a credential directory")
        if resolved_root is not None and (resolved == resolved_root or resolved.is_relative_to(resolved_root)):
            raise ValueError(f"{refusal_prefix}: path is inside the primary checkout")
        # The policy checks name `resolved`. The bytes come from the descriptor. Refuse when
        # those are not the same file, which a parent-directory swap between the two can cause.
        try:
            checked = os.stat(resolved)
        except OSError as exc:
            raise ValueError(f"{refusal_prefix}: not a readable regular file") from exc
        if (checked.st_dev, checked.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError(f"{refusal_prefix}: path changed before read")
        # `stat` looks the caller's path up again, so a later parent swap can make it
        # name the descriptor's file while `resolved` still names a different path.
        # The descriptor's own kernel path is the file the bytes come from.
        try:
            linked = os.readlink(f"/proc/self/fd/{descriptor}")
        except OSError as exc:
            raise ValueError(f"{refusal_prefix}: not a readable regular file") from exc
        fd_path = Path(linked)
        if not fd_path.is_absolute() or linked.endswith(" (deleted)"):
            raise ValueError(f"{refusal_prefix}: path changed before read")
        if _under_credential(fd_path, resolved_home):
            raise ValueError(f"{refusal_prefix}: path is under a credential directory")
        if resolved_root is not None and (fd_path == resolved_root or fd_path.is_relative_to(resolved_root)):
            raise ValueError(f"{refusal_prefix}: path is inside the primary checkout")
        if fd_path != resolved:
            raise ValueError(f"{refusal_prefix}: path changed before read")
        try:
            data = _read_exact(descriptor, info.st_size)
        except ValueError as exc:
            if refusal_prefix != "agy_input_refused" and str(exc).startswith("agy_input_refused:"):
                raise ValueError(f"{refusal_prefix}:{str(exc).partition(':')[2]}") from exc
            raise
        if os.fstat(descriptor).st_nlink > 1:
            raise ValueError(f"{refusal_prefix}: hard link")
    finally:
        os.close(descriptor)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"{refusal_prefix}: not a readable regular file")
    return resolved, data, hashlib.sha256(data).hexdigest()


def _bind_one(index: int, raw: str, root: Path, home: Path) -> dict:
    resolved, data, digest = read_validated_input(
        raw, repo_root=root, home=home, refusal_prefix="agy_input_refused",
    )
    return {
        "bytes": len(data), "data": data, "index": index, "mount": f"{INPUT_MOUNT}/{index}",
        "path": str(resolved), "sha256": digest,
    }


def _read_exact(descriptor: int, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        block = os.read(descriptor, remaining)
        if not block:
            break
        chunks.append(block)
        remaining -= len(block)
    data = b"".join(chunks)
    if len(data) != size or os.read(descriptor, 1):
        raise ValueError("agy_input_refused: not a readable regular file")
    return data


def _input_proof(items: list[dict]) -> list[dict]:
    return [{"bytes": item["bytes"], "mount": item["mount"], "sha256": item["sha256"]} for item in items]


def _input_mismatch(record: dict, receipt: dict) -> str | None:
    options = record.get("options")
    raw = options.get("inputs") if isinstance(options, dict) else None
    if not raw:
        return None
    try:
        expected = json_depth.loads(raw, max_depth=512)
    except ValueError:
        return "agy_read_only_boundary: input digest mismatch"
    if not isinstance(expected, list):
        return "agy_read_only_boundary: input digest mismatch"
    if receipt.get("inputs") != _input_proof(expected):
        return "agy_read_only_boundary: input digest mismatch"
    return None


def discard(task_id: str) -> str | None:
    """Remove a scratch the launcher could not (it was killed), with its credential copy.

    Never raises, so cleanup cannot stop the worker publishing the task; returns the residue error.
    """
    try:
        _remove(scratch(task_id))
    except (OSError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"[:300]
    return None


def apply_tool_results(stdout_path: Path, final_file: Path, task_id: str, *, placed: bool = False) -> tuple[int, int]:
    """Write exported Sources bodies onto the retained stream, then drop the export.

    If the launcher could not export before deleting the scratch, read the files
    that are still there. The read is the adapter's inliner either way.
    """
    from lu_machinery.agent_runtime.adapters.agy import export_saved_step_outputs, merge_saved_step_outputs

    export = tool_results_file(final_file)
    saved: list[dict] = []
    if export.is_file():
        try:
            payload = json_depth.loads(export.read_text(encoding="utf-8"), max_depth=512)
        except (OSError, ValueError):
            payload = None
        if (
            isinstance(payload, dict)
            and payload.get("schema") == "agy-tool-results.v1"
            and isinstance(payload.get("calls"), list)
        ):
            saved = payload["calls"]
    if not saved and not placed:  # peer launches have private exports and never consult a local task's scratch
        app = scratch(task_id) / "runtime" / "home" / ".gemini" / "antigravity-cli"
        if app.is_dir():
            saved = export_saved_step_outputs(app)
    if not stdout_path.is_file():
        return 0, 0
    text = stdout_path.read_text(encoding="utf-8", errors="replace")
    merged, retained, missing = merge_saved_step_outputs(text, saved)
    if merged != text:
        temporary = stdout_path.with_name(f".{stdout_path.name}.{uuid.uuid4().hex}")
        temporary.write_text(merged, encoding="utf-8")
        os.replace(temporary, stdout_path)
    if export.is_file():
        export.unlink()
    return retained, missing


def verify(final_file: Path, task_id: str, record: dict) -> tuple[dict, int | None, str | None]:
    """The receipt summary, the Sources call count and a refusal for the worker.

    Fails closed: a missing, foreign or malformed receipt, a refused boundary, a failed canary or any
    change to the reviewed head or worktree status refuses the run, and only a verified receipt
    supplies a count.
    """
    try:
        receipt = json_depth.loads(receipt_file(final_file).read_text(encoding="utf-8"), max_depth=512)
    except (OSError, ValueError):
        return {}, None, "agy_read_only_boundary: receipt missing or unreadable"
    if not isinstance(receipt, dict) or receipt.get("schema") != SCHEMA or receipt.get("task_id") != task_id:
        return {}, None, "agy_read_only_boundary: receipt invalid"
    summary = {key: receipt.get(key) for key in (
        "status", "reason", "wrapper_sha256", "argv_sha256", "bwrap", "input", "canary", "sources", "egress",
        "egress_overflow_count", "monitor_reads",
    )}
    if "session" in receipt:
        from lu_machinery.dispatcher import session_retention

        if validated := session_retention.validate_session_record(receipt.get("session")):
            summary["session"] = validated
    if receipt.get("status") != "ran":
        return summary, None, f"agy_read_only_boundary: refused: {receipt.get('reason') or 'unknown'}"
    canary = receipt.get("canary")
    if not isinstance(canary, dict) or canary.get("passed") is not True:
        return summary, None, "agy_read_only_boundary: canary did not pass"
    expected = record.get("worktree_base_sha")
    pinned = record.get("pinned_head")
    states = receipt.get("input") if isinstance(receipt.get("input"), dict) else {}
    start, end = states.get("start"), states.get("end")
    if not (isinstance(start, dict) and isinstance(end, dict) and start.get("clean") is True and end.get("clean") is True
            and start.get("head") == end.get("head") == expected and pinned in (None, expected)):
        return summary, None, "review_input_drift: the reviewed worktree changed or left the dispatched head"
    sources = receipt.get("sources") if isinstance(receipt.get("sources"), dict) else {}
    count = sources.get("completed")
    if mismatch := _input_mismatch(record, receipt):
        return summary, None, mismatch
    return summary, count if type(count) is int and count >= 0 else None, None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _open_directory(name: str, parent: int | None = None) -> int:
    """Open a directory for listing after restoring its owner's access, never through a link.

    The sandbox may have left any mode (even 000) on a scratch directory. An O_PATH descriptor needs
    no permission on the directory itself, and with O_NOFOLLOW and O_DIRECTORY it can only name a
    real directory, so its mode is restored through that descriptor before it is reopened.
    """
    anchor = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        own = f"/proc/self/fd/{anchor}"
        os.chmod(own, 0o700)
        return os.open(own, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    finally:
        os.close(anchor)


def _open_below(root: int, parts: tuple[str, ...]) -> int:
    descriptor = os.dup(root)
    for part in parts:
        child = _open_directory(part, descriptor)
        os.close(descriptor)
        descriptor = child
    return descriptor


def _remove(path: Path) -> None:
    """Delete a tree the sandbox could write, never following a link in it.

    Only directories are made accessible (``_open_directory``), because unlinking needs only the
    parent's permission; a link is unlinked, never followed. The walk is iterative, so no nesting
    depth stops it.
    """
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            os.unlink(path)
            return
    except FileNotFoundError:
        return
    root = _open_directory(str(path))
    try:
        stack: list[tuple[str, ...]] = [()]
        while stack:
            parts = stack[-1]
            descriptor = _open_below(root, parts)
            try:
                children = []
                for entry in os.scandir(descriptor):
                    if entry.is_dir(follow_symlinks=False):
                        children.append((*parts, entry.name))
                    else:
                        os.unlink(entry.name, dir_fd=descriptor)
            finally:
                os.close(descriptor)
            if children:
                stack.extend(children)  # emptied first; this directory is revisited afterwards
                continue
            stack.pop()
            if parts:
                parent = _open_below(root, parts[:-1])
                try:
                    os.rmdir(parts[-1], dir_fd=parent)
                finally:
                    os.close(parent)
    finally:
        os.close(root)
    os.rmdir(path)


def _write_private(path: Path, data: bytes, mode: int = 0o600) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def _write_receipt(path: Path, receipt: dict) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    _write_private(temporary, json.dumps(receipt, indent=2, sort_keys=True).encode("utf-8"))
    os.replace(temporary, path)


def _git(worktree: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(worktree), *args], capture_output=True, text=True, timeout=_GIT_TIMEOUT, check=False,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        raise Refused(f"git {args[0]} failed in the worktree")
    return result.stdout


def _input_state(worktree: Path) -> dict:
    """The reviewed head and clean state, allowing only the untracked project-interpreter link."""
    try:
        head = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}").strip()
        status = _git(worktree, "status", "--porcelain=v1", "-z", "--ignore-submodules=none")
        if status == "?? .venv\0":
            local = worktree / ".venv"
            if local.is_symlink() and local.resolve(strict=True) == _venv():
                status = ""
    except (Refused, OSError, RuntimeError, subprocess.SubprocessError):
        return {"head": None, "clean": False}
    return {"head": head, "clean": status == ""}


_SOURCES_START_FAILURE_LIMIT = 16
_SOURCES_ERROR_LIMIT = 4096
_SOURCES_PROTOCOL = "2025-06-18"  # the product's stateless Streamable HTTP contract
# mcp-types 2.2.0 HANDSHAKE_PROTOCOL_VERSIONS. The provider negotiates its own version.
_HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", _SOURCES_PROTOCOL, "2025-11-25")


def _placed_post(message: dict, *, deadline: float, readers: frozenset[str]) -> tuple[dict | None, str, int]:
    """One admitted message. Only an audited tool read can replay, before any response byte."""
    from lu_machinery.ops import verify_run

    method = message["method"]
    body = json.dumps(message, separators=(",", ":")).encode()
    retry = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout", retry
        status, data, elapsed, detail = verify_run._exchange(
            verify_run.DEFAULT_SOURCES + "/mcp", method="POST", timeout=remaining, guarded=True,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            body=body, read_limit=_MAX_LINE,
        )
        if status is not None and status not in ((200,) if "id" in message else (200, 202, 204)):
            return None, f"http_{status}", retry
        if elapsed >= remaining or time.monotonic() >= deadline or detail == "timed out":
            return None, "timeout", retry
        if (not retry and status is None and detail == "no response bytes" and method == "tools/call"
                and message.get("jsonrpc") == "2.0" and "id" in message and message["params"]["name"] in readers):
            retry = 1
            continue
        if status is None or detail:
            return None, "transport", retry
        break
    if "id" not in message:
        return None, "protocol" if data.strip() else "", retry
    try:
        reply = json_depth.loads(data.decode("utf-8"), max_depth=512)
    except (ValueError, RecursionError):
        return None, "protocol", retry
    if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or "method" in reply
            or type(reply.get("id")) is not type(message["id"]) or reply["id"] != message["id"]
            or ("result" in reply) == ("error" in reply)):
        return None, "protocol", retry
    if "error" in reply:
        return reply, "rpc", retry
    result = reply["result"]
    if not isinstance(result, dict):
        return None, "protocol", retry
    if method == "initialize":
        caps, info = result.get("capabilities"), result.get("serverInfo")
        if (not isinstance(caps, dict) or not isinstance(caps.get("tools"), dict)
                or not isinstance(info, dict) or not isinstance(info.get("name"), str)
                or not isinstance(info.get("version"), str)  # the product SDK defaults this to ""
                or result.get("protocolVersion") not in _HANDSHAKE_VERSIONS):
            return None, "protocol", retry
    if method == "tools/list":
        tools = result.get("tools")
        if not isinstance(tools, list) or not all(
            isinstance(tool, dict) and isinstance(tool.get("name"), str) for tool in tools
        ):
            return None, "protocol", retry
    return reply, "", retry


def placed_sources_required(agent: str, options: dict, *, prompt: bytes = b"", repository: dict | None = None) -> bool:
    """Use the same Sources requirement for host selection, peer preflight and read-only projection."""
    from lu_machinery.agent_runtime.sources_read_only import sources_server_path
    from lu_machinery.dispatcher.placement import PLACED_WRITE_AGENTS
    from lu_machinery.dispatcher.providers import is_ukrainian_content_task

    if is_ukrainian_content_task(options):
        return True
    if agent not in PLACED_WRITE_AGENTS:
        return False
    # Only the uploaded brief counts. The runtime skill catalogue lists this skill on every launch.
    if b"verify-ukrainian" in prompt:
        return True
    # Main knows the target registry row. The peer identifies it from the selected primary clone.
    if repository is not None:
        return bool(repository.get("sources_server"))
    from lu_machinery.dispatcher.write_boundary import PLACEMENT_HOST_CONTEXT_ENV

    # hands_serve supplies the binding path. If it disappears the worker must still require it.
    # Registered consumers without a Sources server keep their empty MCP map.
    if not os.environ.get(PLACEMENT_HOST_CONTEXT_ENV):
        return False
    server = sources_server_path()
    return server is not None and server.is_file()


def placed_sources_probe(readers: frozenset[str]) -> str | None:
    """Discover both dictionary and text readers and make one local lookup, without creating provider call evidence."""
    from lu_machinery.ops import verify_run

    required = {"verify_word", "search_text"}
    if not required <= readers:
        return "list_policy"
    deadline = time.monotonic() + verify_run.TOOL_TIMEOUT_S
    requests: tuple[dict, ...] = (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": _SOURCES_PROTOCOL, "capabilities": {}, "clientInfo": {"name": "placement", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "verify_word", "arguments": {"word": verify_run.DEFAULT_WORD}}},
    )
    for request in requests:
        reply, failure, _ = _placed_post(request, deadline=deadline, readers=readers)
        if failure:
            return f"{_SOURCES_PHASE[request['method']]}_{failure}"
        if reply is None:  # accepted notification
            continue
        if request["method"] == "initialize" and reply["result"]["protocolVersion"] != _SOURCES_PROTOCOL:
            return "initialize_protocol"
        if request["method"] == "tools/list":
            available = {tool["name"] for tool in reply["result"]["tools"]
                         if isinstance(tool.get("inputSchema"), dict) and tool["inputSchema"].get("type") == "object"}
            if not required <= available:
                return "list_protocol"
        if request["method"] == "tools/call" and reply["result"].get("isError") is True:
            return "read_failed"
    return None


def _slow_read_reply(message: dict) -> dict:
    """The tool error for a read that ran out of time while the service still answers others."""
    from lu_machinery.ops import verify_run

    text = (f"Tool call failed: {message['params']['name']} (call_timeout: no answer within {verify_run.TOOL_TIMEOUT_S:g}s; "
            "the Sources service answers other lookups). This lookup is unanswered, not empty: repeat it once, or "
            "report it as not checked.")
    return {"jsonrpc": "2.0", "id": message["id"],
            "result": {"content": [{"type": "text", "text": text}], "isError": True}}


class SourcesRelay:
    """Parent-owned Sources MCP for one sandbox: read-only tools only, completed calls counted.

    Local connections get a trusted stdio server. Placed launches use the fixed loopback tunnel.
    Client messages are re-serialized after the check, so the server receives exactly what was
    checked; batches, unknown methods and non-read-only tools are refused. Every forwarded request
    holds its id until answered, so no other request can share it, and a response with an id
    nobody holds is dropped. A call counts once, when the response to its own id is a tool result
    with content and no error.
    """

    def _local_server(self) -> None:
        from lu_machinery.agent_runtime.sources_read_only import SERVER_RELATIVE_PATH

        try:
            binding = host_context.load_host_context()
        except host_context.HostContextError as exc:
            raise Refused(f"sources_host_binding_invalid: {exc.code}") from exc
        if not isinstance(binding, host_context.HostContext):
            raise Refused("sources_host_binding_invalid: full host binding required")
        try:
            self.checkout = product_root()
        except ProductRootError as exc:
            raise Refused("sources_checkout_unavailable: trusted Sources checkout is unavailable") from exc
        product = binding.products[binding.default_product]
        if binding.repos[product.repo] != self.checkout:
            raise Refused("sources_checkout_mismatch: bound product and trusted Sources checkout differ")
        self.server = [str(product.python), "-I", str(self.checkout / SERVER_RELATIVE_PATH)]

    def __init__(
        self, endpoint: Path, readers: frozenset[str], env: dict[str, str], *, capture: BinaryIO | None = None,
        placed: bool = False, on_failure: Callable[[], None] | None = None,
    ):
        if not placed:
            self._local_server()
        self.placed = placed
        self.on_failure = on_failure
        self.initialized = self.retries = self.in_flight = 0
        self.placed_failure: str | None = None
        self.readers, self.env = readers, env
        self.capture = capture
        self.capture_digest = hashlib.sha256()
        self.capture_failed = False
        self.completed = self.failed = 0
        self.tools: dict[str, int] = {}
        self.refused: dict[str, int] = {}  # by method, or by tool for a refused call
        self.start_failures: list[dict] = []
        self.start_failure_overflow_count = 0
        self.lock = threading.Lock()
        self.stopped = False
        self.processes: list[subprocess.Popen] = []
        self.connections: list[socket.socket] = []
        self.listener = socket.socket(socket.AF_UNIX)
        directory = os.open(endpoint.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:  # the descriptor path avoids the sockaddr_un length limit
            self.listener.bind(f"/proc/self/fd/{directory}/{endpoint.name}")
        finally:
            os.close(directory)
        self.listener.listen()
        self.listener.settimeout(0.2)
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def evidence(self) -> dict:
        with self.lock:
            receipt = {"completed": self.completed, "failed": self.failed, "tools": dict(sorted(self.tools.items())),
                       "refused": dict(sorted(self.refused.items())), "start_failures": list(self.start_failures),
                       "start_failure_overflow_count": self.start_failure_overflow_count}
            if self.capture is not None:
                receipt["capture_sha256"] = None if self.capture_failed else self.capture_digest.hexdigest()
            if self.placed:
                receipt.update(initialized=self.initialized, retries=self.retries)
                if self.placed_failure or self.in_flight:
                    receipt["failure"] = self.placed_failure or "pending"
            return receipt

    def _accept(self) -> None:
        while not self.stopped:
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self.lock:
                self.connections.append(connection)
            serve = self._serve_placed if self.placed else self._serve
            threading.Thread(target=serve, args=(connection,), daemon=True).start()

    def _serve_placed(self, connection: socket.socket) -> None:
        """Only the actual client handshake and settled reads enter the launch receipt."""
        from lu_machinery.ops import verify_run

        pending: dict[str, tuple[str, str | None, object]] = {}
        pending_lock = threading.Lock()
        negotiated = initialized = False

        def reply(message: dict) -> None:
            connection.sendall(json.dumps(message, separators=(",", ":")).encode() + b"\n")

        try:
            with connection, connection.makefile("rb") as reader:
                while line := reader.readline(_MAX_LINE + 1):
                    if len(line) > _MAX_LINE:
                        return
                    message = json_depth.loads(line, max_depth=512)
                    if not isinstance(message, dict):
                        return
                    if not self._admit(message, pending, pending_lock, reply, initialized=initialized):
                        continue
                    method = message["method"]
                    with self.lock:
                        if self.stopped:
                            return
                        # A read the client left open proves nothing and voids nothing: only settled reads count.
                        self.in_flight += method != "tools/call"
                    response, failure, retries = _placed_post(
                        message, deadline=time.monotonic() + verify_run.TOOL_TIMEOUT_S, readers=self.readers)
                    if failure == "timeout" and method == "tools/call" and placed_sources_probe(self.readers) is None:
                        # Some readers fetch a page from an outside site. One slow page is that call's failure, as on
                        # main. A connection that cannot serve a local lookup either still stops the run.
                        response, failure = _slow_read_reply(message), ""
                    with self.lock:
                        self.in_flight -= method != "tools/call"
                        self.retries += retries
                        if failure and (failure != "rpc" or method != "tools/call"):
                            self.placed_failure = self.placed_failure or f"{_SOURCES_PHASE[method]}_{failure}"
                        elif method == "initialize":
                            negotiated = response is not None
                        elif method == "notifications/initialized" and negotiated and "id" not in message:
                            initialized = True
                            self.initialized += 1
                        stop = self.placed_failure is not None and not self.stopped
                    if stop and self.on_failure is not None:
                        self.on_failure()
                    if response is None:
                        if not failure:
                            continue
                        return
                    if (result := self._settle(response, pending, pending_lock)) is None:
                        return
                    reply(result)
        except (OSError, ValueError, RecursionError):
            return

    def _serve(self, connection: socket.socket) -> None:
        with self.lock:
            if self.stopped:
                connection.close()
                return
            # Same process group as the launcher, so a killed task takes its servers with it.
            # The validated host binding supplies argv and cwd. Client messages only reach stdin.
            process = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                self.server, cwd=self.checkout, env=self.env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.processes.append(process)
        # Drain all stderr without retaining unbounded output or blocking the server on a full pipe.
        last_error: list[str] = []
        client_closed = threading.Event()

        def drain_stderr() -> None:
            from lu_machinery.secret_redactor import redact_text

            stderr = process.stderr
            assert stderr is not None  # Popen above always creates stderr=PIPE.
            with stderr:
                # Bounded reads drain even a server emitting an enormous unterminated line.
                # Keep the final non-empty line: Python traceback headers carry no cause.
                while line := stderr.readline(_SOURCES_ERROR_LIMIT):
                    if line.strip():
                        error = redact_text(line.decode("utf-8", "replace").rstrip())
                        assert error is not None  # redact_text preserves non-None input.
                        last_error[:] = [error[:_SOURCES_ERROR_LIMIT]]

        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()
        served = False
        pending: dict[str, tuple[str, str | None, object]] = {}
        pending_lock, send_lock = threading.Lock(), threading.Lock()

        def reply(message: dict) -> None:
            with send_lock:
                connection.sendall(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")

        def upstream() -> None:
            try:
                reader = connection.makefile("rb")
                while line := reader.readline(_MAX_LINE + 1):
                    if len(line) > _MAX_LINE:
                        break
                    if not line.strip():
                        continue
                    message = json_depth.loads(line, max_depth=512)
                    if not isinstance(message, dict):
                        break  # batches and non-objects end the connection
                    if self._admit(message, pending, pending_lock, reply):
                        process.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
                        process.stdin.flush()
            except (OSError, ValueError):
                pass
            finally:
                client_closed.set()
                with contextlib.suppress(OSError, ValueError):
                    process.stdin.close()

        threading.Thread(target=upstream, daemon=True).start()
        try:
            while line := process.stdout.readline():
                try:
                    message = json_depth.loads(line, max_depth=512)
                except ValueError:
                    continue
                if isinstance(message, dict) and (message := self._settle(message, pending, pending_lock)) is not None:
                    served = True
                    reply(message)
        except OSError:
            pass
        finally:
            # EOF can precede process exit by a scheduler tick. Distinguish a natural startup
            # exit from our own shutdown, and publish diagnostics before the client sees EOF.
            try:
                returncode = process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    process.kill()
                process.wait()
            else:
                stderr_thread.join(timeout=2)
                with self.lock:
                    if not served and not self.stopped and not client_closed.is_set():
                        if len(self.start_failures) < _SOURCES_START_FAILURE_LIMIT:
                            self.start_failures.append({"returncode": returncode,
                                                        "first_error": last_error[0] if last_error else ""})
                        else:
                            self.start_failure_overflow_count += 1
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()

    def _admit(self, message: dict, pending: dict, pending_lock: threading.Lock, reply, *,
               initialized: bool = False) -> bool:
        method = message.get("method")
        if method is None:
            return False  # the server sends no requests, so the client has nothing to answer
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        name = params.get("name") if method == "tools/call" else None
        request_id = message.get("id")
        allowed = isinstance(method, str) and method in _SOURCES_PHASE
        if method == "tools/call":
            allowed = allowed and (not self.placed or initialized) and isinstance(name, str) and name in self.readers
        if allowed and "id" in message:
            key = json.dumps(request_id)
            with pending_lock:
                allowed = type(request_id) in (int, str) and key not in pending
                if allowed:
                    arguments = params.get("arguments", {}) if self.capture is not None else None
                    pending[key] = (method, name, arguments)
        elif allowed and method in ("tools/call", "tools/list"):
            allowed = False  # a call without an id could never be matched to its result
        if not allowed:
            label = f"tools/call:{name}" if method == "tools/call" else str(method)[:64]
            if self.placed:
                label = "tool" if method == "tools/call" else "method"
            with self.lock:
                self.refused[label] = self.refused.get(label, 0) + 1
            if "id" in message:
                reply({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32601, "message": "refused by the read-only Sources boundary"}})
        return allowed

    def _settle(self, message: dict, pending: dict, pending_lock: threading.Lock) -> dict | None:
        if "method" in message:
            return None if "id" in message else message  # notifications pass; server requests do not
        with pending_lock:
            entry = pending.pop(json.dumps(message.get("id")), None)
        if entry is None:
            return None  # no forwarded request holds this id
        method, name, arguments = entry
        result = message.get("result")
        if method == "tools/list" and isinstance(result, dict) and isinstance(result.get("tools"), list):
            result["tools"] = [tool for tool in result["tools"] if isinstance(tool, dict) and tool.get("name") in self.readers]
        elif method == "tools/call":
            completed = ("error" not in message and isinstance(result, dict) and result.get("isError") is not True
                         and isinstance(result.get("content"), list))
            with self.lock:
                if self.capture is not None and self.stopped:
                    return None
                if completed:
                    self.completed += 1
                    self.tools[name] = self.tools.get(name, 0) + 1
                    if self.capture is not None and not self.capture_failed:
                        # The trusted MCP server's response still contains the body
                        # here, even if the provider will show only a spill notice.
                        try:
                            line = (json.dumps({"tool": name, "arguments": arguments, "result": result}) + "\n").encode()
                            if self.capture.write(line) != len(line):
                                raise OSError("short Sources capture write")
                        except (OSError, ValueError):
                            self.capture_failed = True
                        else:
                            self.capture_digest.update(line)
                else:
                    self.failed += 1
        return message

    def cleanup(self) -> None:
        with self.lock:
            self.stopped = True
            connections, processes = list(self.connections), list(self.processes)
        self.listener.close()
        self.thread.join(timeout=2)
        for connection in connections:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()
        for process in processes:
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)


def _host_abstract_socket() -> str | None:
    """One listening abstract Unix socket of the host's network namespace, if any."""
    with contextlib.suppress(OSError):
        for line in Path("/proc/net/unix").read_text(errors="replace").splitlines()[1:]:
            fields = line.split()
            # State 01 is listening; the path field starts with @ for an abstract name.
            if len(fields) >= 8 and fields[5] == "01" and fields[7].startswith("@") and fields[7][1:].isprintable():
                return fields[7][1:]
    return None


_GIT_CONFIG_KEYS = re.compile(
    r"(core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks"
    r"|autocrlf|eol|safecrlf|checkstat|trustctime|quotepath|sparsecheckout|sparsecheckoutcone|splitindex"
    r"|untrackedcache)|extensions\.[a-z0-9]+)"
)


def _safe_git_config(source: Path) -> bytes:
    """A copy of a Git config holding only the repository-format keys a read-only Git needs."""
    listed = subprocess.run(["git", "config", "--file", str(source), "--no-includes", "--null", "--list"],
                            capture_output=True, timeout=_GIT_TIMEOUT, check=False, stdin=subprocess.DEVNULL)
    if listed.returncode:
        raise Refused("the Git config cannot be read for sanitizing")
    lines = []
    for entry in listed.stdout.split(b"\0"):
        key, _, value = entry.decode("utf-8", "replace").partition("\n")
        if _GIT_CONFIG_KEYS.fullmatch(key) and re.fullmatch(r"[A-Za-z0-9._-]*", value):
            section, _, name = key.rpartition(".")
            lines.append(f"[{section}]\n\t{name} = {value}\n")
    return "".join(lines).encode()


def _empty_store_slot(worktree: Path, relative: str) -> None:
    """Inspect every component without following branch-controlled symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with contextlib.ExitStack() as stack:
            descriptor = os.open(worktree, flags)
            stack.callback(os.close, descriptor)
            parts = Path(relative).parts
            for part in parts[:-1]:
                descriptor = os.open(part, flags, dir_fd=descriptor)
                stack.callback(os.close, descriptor)
            try:
                os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise Refused("worktree_local_store")
    except FileNotFoundError:
        return
    except OSError:
        raise Refused("worktree_local_store") from None


def _trusted_database(worktree: Path, repository: Path, relative: str) -> Path:
    """Select only from the agreed primary, independently of worktree content."""
    from lu_machinery.storage.topology import STORE_FILES, inspect_selector

    if relative not in {f"data/{STORE_FILES[name][0]}" for name in ("sources", "vesum")}:
        raise Refused("unsupported_read_store")
    _empty_store_slot(worktree, relative)
    trusted = repository / relative
    try:
        if os.path.realpath(trusted.parent) != str(trusted.parent):
            raise Refused("store_parent_not_real_directory")
        if not stat.S_ISDIR(trusted.parent.lstat().st_mode):
            raise Refused("store_parent_not_real_directory")
        if relative == f"data/{STORE_FILES['sources'][0]}":
            selection = inspect_selector(trusted)
            if selection.layout not in {"selector", "legacy_file"} or selection.generation is None:
                raise Refused(selection.reason)
            trusted = selection.generation
        if not stat.S_ISREG(trusted.lstat().st_mode):
            raise Refused("store_not_regular_file")
    except OSError:
        raise Refused("store_unavailable") from None
    return trusted


def _store_sidecars(target: Path) -> list[Path]:
    """Only a selected file's own existing regular sidecars may be exposed."""
    result = []
    for suffix in ("-wal", "-shm"):
        path = target.with_name(target.name + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise Refused("store_sidecar_not_regular_file")
        result.append(path)
    return result


def _store_read_expectation(store: str, target: Path, sidecars: list[Path]) -> list[dict]:
    read = {"status": "read", "store": store, "reason": None}
    with target.open("rb") as stream:
        header = stream.read(20)
    wal = header.startswith(b"SQLite format 3\0") and header[18:20] == b"\x02\x02"
    if wal and target.with_name(target.name + "-shm") not in sidecars:
        return [read, {"status": "refused", "store": store, "reason": "wal_sidecars_unavailable"}]
    return [read]


def _probe_passed(probe: dict) -> bool:
    expected = probe.get("expect")
    if probe.get("op") == "store_read":
        return isinstance(expected, list) and probe.get("outcome") in expected
    return probe.get("outcome") == expected


def _write_error(path: Path) -> str:
    """The error a write-open must give inside: EROFS, or EACCES first for a file whose mode denies writes.

    The kernel checks a file's permission bits before the mount's read-only flag, so a host file
    without write permission (sources.db is 0444) cannot show EROFS on open; its ``chmod`` probe can.
    """
    return "EROFS" if os.access(path, os.W_OK) else "EACCES"


def _venv() -> Path:
    """The launcher environment, always needed by the trusted hooks."""
    return Path(sys.executable).parent.parent.resolve(strict=True)


def _host_uvs(repository: Path, worktree: Path) -> list[Path]:
    """The host's uv installs, in the order to try them, never one a reviewed checkout supplies.

    The user and system install directories come first. ``PATH`` can hold a reviewed entry, so it adds only a uv
    that nobody but root can replace or redirect: the entry, the binary and every directory above both are root's.
    A host can pin the project's required version there while the user's copy is another version (#3162).
    """
    reviewed = [path.resolve(strict=True) for path in (repository, worktree)]
    fixed = [str(Path.home() / ".local/bin"), "/usr/local/bin", *os.defpath.split(os.pathsep)]
    found: list[Path] = []
    for directory in dict.fromkeys((*fixed, *os.environ.get("PATH", "").split(os.pathsep))):
        binary = shutil.which("uv", path=directory) if os.path.isabs(directory) else None
        if binary is None:
            continue
        uv = Path(binary).resolve(strict=True)
        if directory not in fixed:
            entry = Path(directory).resolve(strict=True)
            owned = [path.stat() for path in {entry, *entry.parents, uv, *uv.parents}]
            if any(info.st_uid != 0 or info.st_mode & 0o022 for info in owned):
                continue
        if any(uv.is_relative_to(path) for path in reviewed):
            raise Refused("review_test_environment_unavailable: trusted uv required")
        if uv not in found:
            found.append(uv)
    if not found:
        raise Refused("review_test_environment_unavailable: trusted uv required")
    return found


# The version line of the project's own editable entry in uv.lock, which every post-release bump changes.
_LOCK_OWN_VERSION = re.compile(rb'(\n\[\[package\]\]\nname = "lu-machinery"\nversion = ")\d{1,9}\.\d{1,9}\.\d{1,9}'
                               rb'("\nsource = \{ editable = "\." \}\n)')


def _uv_time_left(deadline: float | None) -> float:
    """The limit of one uv command: its own, or what is left until the caller's ``deadline`` (monotonic)."""
    return _UV_SYNC_TIMEOUT if deadline is None else max(0, deadline - time.monotonic())


# The main commit whose uv.lock the reviewer's prompt was compared with, passed from the prompt to the boundary.
REVIEW_MAIN_ENV = "LU_REVIEW_MAIN_COMMIT"


def _lock_matches(worktree: Path, lock: bytes) -> bool:
    """Whether the reviewed uv.lock is main's. Its bytes are compared, never parsed: the file is untrusted.

    The project's own version may differ: the project is never installed for a review (#3170).
    """
    candidate = worktree / "uv.lock"
    if candidate.is_symlink() or not candidate.is_file():
        raise Refused("review_test_environment_stale: uv.lock is not a regular file")
    if candidate.stat().st_size > len(lock) + 32:
        return False
    return _LOCK_OWN_VERSION.sub(rb"\1\2", candidate.read_bytes()) == _LOCK_OWN_VERSION.sub(rb"\1\2", lock)


def _test_packages(lock: bytes) -> dict[str, list[dict]]:
    """The packages that ``_machinery_test_venv`` installs from this lock, by name. Platform markers are ignored."""
    import tomllib

    packages: dict[str, list[dict]] = {}
    needs: dict[tuple[str, str], list[dict]] = {}  # by package and extra; "" is the package itself
    for entry in tomllib.loads(lock.decode())["package"]:
        packages.setdefault(entry["name"], []).append(entry)
        for extra, edges in {**entry.get("optional-dependencies", {}), "": entry.get("dependencies", [])}.items():
            needs.setdefault((entry["name"], extra), []).extend(edges)
    own = packages.pop("lu-machinery")[0]
    groups = own.get("dev-dependencies", {})
    wanted = [{"name": "lu-machinery", "extra": list(own.get("optional-dependencies", {}))},
              *groups.get("test", []), *groups.get("typecheck", [])]
    selected = set()
    while wanted:
        edge = wanted.pop()
        selected.add(edge["name"])
        for extra in ("", *edge.get("extra", [])):
            wanted += needs.pop((edge["name"], extra), [])  # each once, so a cycle ends
    return {name: packages[name] for name in selected & packages.keys()}


def _lock_difference(worktree: Path, lock: bytes) -> str:
    """The test packages that differ between the reviewed uv.lock and main's, as short text for the reviewer.

    The reviewed file is untrusted: only a few plain names and versions from it reach the text.
    """
    candidate = worktree / "uv.lock"
    if candidate.stat().st_size > 4 * len(lock) + 4096:
        return "unknown, because the reviewed uv.lock is too large"

    def plain(value: object) -> str:
        return value if isinstance(value, str) and re.fullmatch(r"[\w.+!-]{1,60}", value, re.ASCII) else "?"

    def versions(found: list[dict]) -> str:
        return " and ".join(plain(entry.get("version")) for entry in found[:3]) or "none"

    try:  # everything that reads the reviewed data: no value in it may stop the launch
        new, old = _test_packages(candidate.read_bytes()), _test_packages(lock)
        names = [name for name in sorted(new.keys() | old.keys()) if new.get(name) != old.get(name)]
        shown = [f"{plain(name)} (reviewed: {versions(new.get(name, []))}; installed: {versions(old.get(name, []))})"
                 for name in names[:20]]
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        return "unknown, because the reviewed uv.lock cannot be read"
    more = [f"and {len(names) - 20} more"] if len(names) > 20 else []
    return ", ".join(shown + more) or "none, but other settings of the lock differ"


def _main_lock(repository: Path, main: str | None = None) -> tuple[str, bytes]:
    """The fetched main commit, or the given one, and its uv.lock."""
    from lu_machinery.dispatcher.git import _verification_git

    head = _verification_git(repository, "rev-parse", "--verify", f"{main or 'refs/remotes/origin/main'}^{{commit}}")
    return head, _verification_git(repository, "cat-file", "blob", f"{head}:uv.lock", strip=False).encode()


def review_lock_notice(worktree: Path) -> tuple[str, str | None]:
    """What a reviewer must know when its test environment lacks packages of the reviewed uv.lock (#2506).

    Also the main commit it was compared with. The environment must come from that commit: main can move between
    the prompt and the environment, and the prompt would then describe another one.
    """
    if not (worktree / "uv.lock").is_file():
        return "", None
    try:
        repository = main_checkout_root(worktree)
        if _review_binding(repository)[1] != "machinery":
            return "", None
        main, lock = _main_lock(repository)
        if _lock_matches(worktree, lock):
            return "", main
        difference = _lock_difference(worktree, lock)
    except (Refused, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return "", None  # the boundary meets the same error, or refuses a lock that differs
    return (
        "The test environment (.venv) holds only the packages that main's uv.lock pins. Nothing from the reviewed "
        f"change is installed. Packages that differ: {difference}. A test that needs one of them can fail or be "
        "skipped here for that reason alone: say so in your reply, and use the CI result for it.\n\n"
    ), main


def _machinery_test_venv(repository: Path, worktree: Path, scratch: Path, deadline: float | None = None,
                         *, told_main: str | None = None) -> Path:
    """Stage CI's wheel-only test closure in private scratch, never installing from a PR.

    Only the fetched main commit supplies uv inputs. A reviewed lock that differs is refused, never a silently
    stale environment, unless ``review_lock_notice`` compared it with the main commit ``told_main``.
    """
    import sysconfig

    from lu_machinery.dispatcher.git import _verification_git

    head, lock = _main_lock(repository, told_main)
    if not _lock_matches(worktree, lock) and not told_main:
        raise Refused("review_test_environment_stale: uv.lock differs from origin/main")
    project = scratch.resolve(strict=True) / "review-test-project"
    project.mkdir(mode=0o700)
    (project / "uv.lock").write_bytes(lock)
    config = _verification_git(repository, "cat-file", "blob", f"{head}:pyproject.toml", strip=False)
    (project / "pyproject.toml").write_text(config, encoding="utf-8")
    # Match tests.yml. Never execute a build backend, resolve unpinned versions, or
    # inherit a project-environment override pointing at a shared installation.
    # uv itself refuses at once when it is not the project's required version: try the next install.
    for uv in _host_uvs(repository, worktree):
        result = subprocess.run(
            ["uv", "sync", "--locked", "--no-build", "--no-install-project", "--all-extras",
             "--group", "test", "--group", "typecheck", "--no-python-downloads",
             "--python", str(Path(sys.executable).resolve(strict=True))],
            executable=uv, cwd=project,
            env={"HOME": str(Path.home()), "PATH": os.defpath, "UV_PROJECT_ENVIRONMENT": str(project / ".venv")},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=_uv_time_left(deadline), check=False,
        )
        if result.returncode == 0:
            break
    else:
        raise Refused("review_test_environment_unavailable: locked uv sync failed")
    root = project / ".venv"
    # Isolated Python children also need the installed machinery package and its
    # metadata. Share only those from the already-mounted release, never its dependencies.
    site = Path(sysconfig.get_path("purelib")).resolve(strict=True)
    target = root / site.relative_to(_venv())
    for source in (site / "lu_machinery", site / "agents_extensions", *site.glob("lu_machinery-*.dist-info")):
        if source.is_dir():
            (target / source.name).symlink_to(source, target_is_directory=True)
    return root


def provision_primary_venv(repository: Path, deadline: float | None = None) -> None:
    """Create the ``.venv`` a primary checkout lacks, from the uv.lock of its fetched main commit (#3193).

    The caller names a checkout its host registered. An existing ``.venv`` is never changed. Nothing is built, so a
    checkout whose lock needs a build keeps no ``.venv``. The environment appears by one rename. ``deadline``
    (monotonic) bounds the wait for another attempt and the installation together.
    """
    from lu_machinery.dispatcher.git import _verification_git, lock_until

    local = repository / ".venv"
    if os.path.lexists(local):
        return
    try:
        head = _verification_git(repository, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
        inputs = {name: _verification_git(repository, "cat-file", "blob", f"{head}:{name}", strip=False)
                  for name in ("pyproject.toml", "uv.lock")}
    except subprocess.CalledProcessError:
        return  # main has no locked Python project
    deadline = time.monotonic() + _uv_time_left(deadline)
    with (repository / ".git/lu-venv.lock").open("ab") as lock:
        if not lock_until(lock, deadline):
            raise Refused("review_test_environment_unavailable: another installation holds the lock")
        if os.path.lexists(local):
            return
        for leftover in (repository / ".git").glob("lu-venv-*"):
            shutil.rmtree(leftover)  # an attempt killed before it finished; every attempt holds this lock
        with tempfile.TemporaryDirectory(prefix="lu-venv-", dir=repository / ".git") as temp:
            project, target = Path(temp) / "project", Path(temp) / "venv"
            project.mkdir()
            for name, text in inputs.items():
                (project / name).write_text(text, encoding="utf-8")
            python = str(Path(sys.executable).resolve(strict=True))
            env = {"HOME": str(Path.home()), "PATH": os.defpath, "UV_PROJECT_ENVIRONMENT": str(target)}
            commands = (["uv", "venv", "--relocatable", "--clear", "--no-python-downloads", "--python", python, str(target)],
                        ["uv", "sync", "--frozen", "--no-build", "--no-install-project", "--all-extras",
                         "--no-python-downloads", "--python", python])
            for uv in _host_uvs(repository, repository):
                # Fixed argv lists for a trusted uv; no shell.
                if all(subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                        argv, executable=uv, cwd=project, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                        timeout=_uv_time_left(deadline), check=False).returncode == 0 for argv in commands):
                    os.rename(target, local)
                    return
    raise Refused("review_test_environment_unavailable: locked uv sync failed")


def _review_binding(repository: Path) -> tuple[host_context.HostContext | host_context.SandboxStateContext | None, str | None]:
    """The host binding and the registered key of the checkout under review."""
    from lu_machinery.dispatcher.write_boundary import PLACEMENT_HOST_CONTEXT_ENV
    from lu_machinery.orchestration.fleet_repos import fleet_repo_for_checkout

    try:
        binding = host_context.load_host_context(role="state")
    except host_context.HostContextError as exc:
        if exc.code != "missing_context" or host_context.CONTEXT_ENV in os.environ:
            raise
        binding = None
    if isinstance(binding, host_context.SandboxStateContext) and (source := os.environ.get(PLACEMENT_HOST_CONTEXT_ENV)):
        # hands_serve selected this checkout as LU_PRODUCT_ROOT after projecting
        # the original binding. Validate the original only in the host launcher.
        env = dict(os.environ)
        env.pop("LU_PRODUCT_ROOT", None)
        if source == str(host_context.DEFAULT_PATH):
            env.pop(host_context.CONTEXT_ENV)
        else:
            env[host_context.CONTEXT_ENV] = source
        original = host_context.load_host_context(role="state", env=env)
        if (not isinstance(original, host_context.HostContext) or original.state_root != binding.state_root
                or original.host_id != binding.host_id or original.config_dir != binding.config_dir):
            raise Refused("review_test_environment_unavailable: placement binding mismatch")
        binding = original
    if isinstance(binding, host_context.HostContext):
        key = next((name for name, path in binding.repos.items() if path == repository), None)
    else:
        # A placed worker receives a state-only projection. Identify its registered primary by Git.
        row = fleet_repo_for_checkout(repository)
        key = row.key if row is not None else None
    return binding, key


def _review_venv(repository: Path, worktree: Path, scratch: Path, deadline: float | None = None,
                 *, told_main: str | None = None) -> Path:
    """Select a trusted test runner independently of the launcher and its hooks."""
    binding, key = _review_binding(repository)
    if key == "machinery":
        try:
            return _machinery_test_venv(repository, worktree, scratch, deadline, told_main=told_main)
        except subprocess.SubprocessError:
            raise Refused("review_test_environment_unavailable: locked environment setup failed") from None

    local = repository / ".venv"
    if os.path.lexists(local) and _git(repository, "ls-files", "-z", "--", ".venv"):
        raise ValueError("the primary .venv is tracked")
    if local.is_dir() and not local.is_symlink():
        root = local
    else:
        product = (next((p for p in binding.products.values() if p.repo == key), None)
                   if isinstance(binding, host_context.HostContext) else None)
        # A Node-only checkout keeps the launcher for helpers and its existing site toolchain.
        manifests = {"pyproject.toml", "uv.lock", "setup.py", "setup.cfg", "Pipfile"}
        if key and product is None and any(path.name in manifests or path.match("requirements*.txt")
                                           for tree in (repository, worktree) for path in tree.iterdir()):
            raise Refused("review_test_environment_unavailable: primary .venv required")
        root = product.python.parent.parent.resolve(strict=True) if product else _venv()
        if os.path.lexists(local) and (not local.is_symlink() or local.resolve(strict=True) != root):
            raise ValueError("the primary .venv is not the bound environment")
    python = root / "bin/python"
    if (root in _FORBIDDEN_TOOLCHAIN_ROOTS or Path.home().resolve().is_relative_to(root)
            or _under_credential(root, Path.home().resolve()) or root.resolve(strict=True) != root
            or python.parent.is_symlink() or not (root / "pyvenv.cfg").is_file()
            or not python.is_file() or not os.access(python, os.X_OK)):
        raise ValueError("the review environment is not a usable virtual environment")
    return root


def _review_reads(root: Path, *, aliases: dict[Path, Path] | None = None) -> list[Path]:
    """Add the test environment without letting its python link grant arbitrary host directories."""
    reads = _venv_reads(aliases=aliases)
    if root == reads[0]:
        return reads
    extra = _venv_reads(root, aliases=aliases)
    for directory in extra[1:]:
        if directory in reads or directory == Path("/usr/bin"):
            continue
        # A second managed Python needs its own standard library, too.
        prefix = directory.parent
        if (directory.name != "bin" or prefix.parent != Path.home().resolve() / ".local/share/uv/python"
                or not (prefix / "lib").is_dir() or (prefix / "lib").is_symlink()):
            raise ValueError("the review interpreter leaves the trusted Python installations")
        reads.append(prefix / "lib")
    return [*reads, *extra]


def _venv_reads(root: Path | None = None, *, aliases: dict[Path, Path] | None = None) -> list[Path]:
    """The venv and canonical directories needed to resolve its interpreter.

    AGY also projects directory links in the installed runtime's executable
    path. The links expose no host reads beyond these canonical mounts.
    """
    root = root or _venv()
    reads, link = [root], root / "bin" / "python"
    for _ in range(40):
        if not link.is_symlink():
            return reads
        hop = link.parent / os.readlink(link)
        if aliases is not None and hop.parent != hop.parent.resolve(strict=True):
            for directory in (*reversed(hop.parent.parents), hop.parent):
                if directory.is_symlink():
                    alias = directory.parent.resolve(strict=True) / directory.name
                    target = directory.resolve(strict=True)
                    if target in _FORBIDDEN_TOOLCHAIN_ROOTS or not target.is_dir():
                        raise Refused("agy_hook_interpreter_directory_link_refused")
                    aliases[alias] = target
        link = hop.parent.resolve(strict=True) / hop.name
        if not link.parent.is_relative_to(root) and link.parent not in reads:
            reads.append(link.parent)
    raise ValueError("the project interpreter link chain is too long")


_FORBIDDEN_TOOLCHAIN_ROOTS = frozenset({
    Path("/"), Path("/home"), Path("/root"), Path("/opt"), Path("/usr"),
    Path("/usr/local"), Path("/var"), Path("/tmp"), Path("/etc"), Path("/proc"), Path("/sys"),
})


def _admit_toolchain_read_dir(path: Path, *, home: Path, reject_root: Path, worktree: Path) -> Path:
    """Validate one canonical directory before binding it read-only into the AGY sandbox."""
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise Refused("node_toolchain_sandbox_refused: resolved Node toolchain directory is unreadable") from exc
    if not resolved.is_dir():
        raise Refused("node_toolchain_sandbox_refused: resolved Node toolchain path is not a directory")
    if (
        resolved in _FORBIDDEN_TOOLCHAIN_ROOTS
        or home.is_relative_to(resolved)
        or _under_credential(resolved, home)
        or resolved.is_relative_to(reject_root)
        or resolved.is_relative_to(worktree)
    ):
        raise Refused("node_toolchain_sandbox_refused: resolved Node toolchain path is not eligible for read-only mount")
    return resolved


def _node_toolchain_reads(bin_dir: Path, *, home: Path, reject_root: Path, worktree: Path) -> list[Path]:
    """Read-only mounts for a worktree-pinned Node/npm toolchain: ``bin/`` and its sibling ``lib/node_modules``."""
    try:
        resolved_home = home.resolve()
        resolved_reject = reject_root.resolve()
        resolved_worktree = worktree.resolve()
    except (OSError, RuntimeError) as exc:
        raise Refused("node_toolchain_sandbox_refused: sandbox boundary root is unreadable") from exc
    reads = [_admit_toolchain_read_dir(bin_dir, home=resolved_home, reject_root=resolved_reject, worktree=resolved_worktree)]
    if reads[0].name == "bin":
        modules = reads[0].parent / "lib" / "node_modules"
        if os.path.lexists(modules):
            resolved_modules = _admit_toolchain_read_dir(
                modules, home=resolved_home, reject_root=resolved_reject, worktree=resolved_worktree
            )
            if resolved_modules not in reads:
                reads.append(resolved_modules)
    return reads


_SYSTEM_PYTHONS = Path("/usr/local/lib")  # not-a-parameter: fixed system path


def _trusted_base(base: Path, home: Path) -> bool:
    """Whether a base is the system's Python, one of uv's own, or one that only root could have put in place."""
    if base == Path("/usr") or base.parent == home / ".local/share/uv/python":
        return True
    if _SYSTEM_PYTHONS not in base.parents:
        return False
    owned = [os.lstat(folder) for folder in (base / "bin", base / "lib", base, *base.parents)]
    return all(folder.st_uid == 0 and not folder.st_mode & 0o022 for folder in owned)


def _worker_python(home: Path) -> tuple[Path | None, list[Path], str]:
    """The pinned worker Python behind ``~/.local/bin/python``: its folder, its read-only mounts and what the receipt says.

    The mounts are that one folder and ``bin`` and ``lib`` of the base interpreter its ``pyvenv.cfg`` names. The base is a
    trusted one (``_trusted_base``) and all these folders are real. Any other layout mounts nothing: a link or a ``home``
    line that leads elsewhere never opens another host directory.
    """
    link, store = home / ".local/bin/python", home.resolve() / ".local/lib"
    if not os.path.lexists(link):
        return None, [], "not installed: ~/.local/bin/python is absent"
    try:
        root = link.resolve(strict=True).parents[1]
        if root.parent != store or not root.name.startswith("lu-worker-python-"):
            return None, [], "not installed: ~/.local/bin/python is not the worker Python"
        config = dict(re.findall(r"(?m)^(\w+) *= *(.+?) *$", (root / "pyvenv.cfg").read_text(encoding="utf-8")))
        base = Path(config["home"]).parent
        # The mounts keep no directory links, so both the config and bin/python must name the real folder.
        usable = (_trusted_base(base, home.resolve())
                  and all(folder.resolve(strict=True) == folder and folder.is_dir()
                          for folder in (root / "bin", base / "bin", base / "lib"))
                  and Path(os.readlink(root / "bin/python")).parent == base / "bin" and (root / "bin/python").is_file()
                  and any(base.glob("lib/python3.*/os.py")))
    except (OSError, RuntimeError, KeyError, IndexError, ValueError) as exc:
        return None, [], f"unusable: {type(exc).__name__}"
    if not usable:
        return None, [], "unusable: its base interpreter is not a trusted Python installation"
    return root, [root, base / "bin", base / "lib"], root.name


def _link_interpreter(worktree: Path, target: Path | None = None) -> bool:
    """Expose the project venv as the worktree's ``.venv``; return whether this call created the link.

    Shell and interpreter run only inside this boundary (decision REVIEW-BOUNDARY-1101, #12378). An
    existing ``.venv`` is kept only when it already links to the project venv, so the reviewed
    checkout cannot substitute its own interpreter.
    """
    local, target = worktree / ".venv", target or _venv()
    if os.path.lexists(local):
        if not local.is_symlink() or local.resolve(strict=True) != target:
            raise ValueError("the worktree's .venv is not the project interpreter")
        return False
    try:
        local.symlink_to(target, target_is_directory=True)
    except FileExistsError:  # a concurrent shell command of the same run linked it first
        return _link_interpreter(worktree, target)
    return True


def _registered_row(slug: str, repos: Mapping[str, FleetRepo]) -> tuple[bool, FleetRepo | None]:
    """Whether ``slug`` is a baked slug of a registered row, and that row only when ``slug`` is its active slug.

    A registered row's inactive slug, or one whose selector is missing or untrusted, is registered with no row:
    callers treat that as final and never fall back to another rule for it.
    """
    from lu_machinery.orchestration.fleet_repos import FleetRepoError, require_active_slug, resolve_fleet_repo_by_slug

    try:
        resolve_fleet_repo_by_slug(slug, repos=repos)
    except FleetRepoError:
        return False, None
    try:
        return True, require_active_slug(slug, repos=repos).repo
    except (FleetRepoError, OSError, ValueError):
        return True, None


def public_repository(slug: str) -> bool:
    """Whether ``slug`` is the active slug of a registered fleet repository authorized as public (decision A6).

    Registration alone is not eligibility: the registry also lists private repositories. A worker's network
    reaches the public internet, so the host login reads or publishes for it only in a registered repository
    whose authorized visibility (``FleetRepo.authorized_visibility``) is public; a private, unknown, inactive or
    unreadable selection is refused. A slug no registered row bakes may still be the default repository's
    configured GitHub name (#12681); a registered row's inactive slug never is.
    """
    from lu_machinery.common.repo_root import configured_github_slug
    from lu_machinery.orchestration.fleet_repos import FleetRepoError, ascii_repo_slug, load_fleet_repos

    if not (isinstance(slug, str) and _GH_REPO.fullmatch(slug)):
        return False
    try:
        repos = load_fleet_repos()
        registered, repo = _registered_row(slug, repos)
        if registered:
            return repo is not None and repo.authorized_visibility == "public"
        configured = configured_github_slug()
    except (FleetRepoError, OSError, ValueError):
        return False
    slug_folded = ascii_repo_slug(slug, strip=False)
    configured_folded = ascii_repo_slug(configured, strip=False)
    if slug_folded is None or configured_folded is None:
        return False
    return slug_folded == configured_folded and any(
        repo.default and repo.authorized_visibility == "public" for repo in repos.values()
    )


def private_repository(slug: str) -> bool:
    """Whether ``slug`` is the active slug of a registered fleet repository authorized as private (#565, C-5541).

    Only the write boundary's broker uses this, and only to act on the task's own repository, branch and PR
    frozen at launch. It never widens ``public_repository``: the read-only relays here stay public-only.
    """
    from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

    if not (isinstance(slug, str) and _GH_REPO.fullmatch(slug)) or public_repository(slug):
        return False
    try:
        _, repo = _registered_row(slug, load_fleet_repos())
    except (FleetRepoError, OSError, ValueError):
        return False
    return repo is not None and repo.authorized_visibility == "private"


def origin_repository(checkout: Path) -> str | None:
    """The ``OWNER/REPO`` of ``checkout``'s ``origin`` on github.com, read on the host, or None."""
    try:
        raw_url = subprocess.run(  # fixed argv: the host's Git, no user or system configuration
            ["git", "-C", str(checkout), "config", "--get", "remote.origin.url"], capture_output=True, text=True,
            timeout=30, check=False, stdin=subprocess.DEVNULL,
            env={"PATH": os.defpath, "HOME": "/", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if not raw_url.isascii():
        return None
    url = raw_url.strip()
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                         r"([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?", url)
    return match.group(1) if match else None


def gh_refusal(argv) -> str | None:
    """Why the boundary's ``gh`` relay refuses ``argv``, or None for one of the route's read-only forms."""
    return _gh_parse(argv)[0]


def gh_selection(argv, checkout: Path, environment=None) -> tuple[list[str] | None, str]:
    """The argv the host's ``gh`` runs for ``argv`` and its repository, or None and the refusal (decision A6).

    ``environment`` is the caller's ``GH_REPO`` and ``GH_HOST``, as the shim sends them. The repository is the one
    ``--repo``/``-R`` or ``GH_REPO`` names (all of them the same one), else ``checkout``'s origin, resolved here on
    the host. It must be a registered public repository. The argv the host runs names it first, right after the
    subcommand, and the host's gh runs without GH_REPO, so gh never picks a repository of its own from Git remotes
    or its default-repository setting, and any later ``--repo`` gh reads (it keeps the last one) is the same one.
    """
    refusal, named = _gh_parse(argv, environment)
    if refusal is not None:
        return None, refusal
    if len({name.casefold() for name in named}) > 1:
        return None, "the gh request names more than one repository"
    selected = named[0] if named else origin_repository(checkout)
    if selected is None:
        return None, "the repository cannot be resolved; name a registered public one with --repo OWNER/REPO"
    if not public_repository(selected):
        return None, "only a registered public repository is read through the host's login"
    return [argv[0], argv[1], "--repo", selected, *argv[2:]], selected


def _gh_parse(argv, environment=None) -> tuple[str | None, list[str]]:
    """The refusal of ``argv``, or None, and every repository it names with ``--repo``/``-R`` or ``GH_REPO``.

    The arguments are read as gh's flag parser reads them, with the arity of the form's own flags: a value flag
    takes ``=VALUE``, the rest of its shorthand cluster or the next argument; a boolean takes none.
    """
    if not (isinstance(argv, list) and 2 <= len(argv) <= 64
            and all(isinstance(arg, str) and "\0" not in arg and len(arg) <= 4096 for arg in argv)):
        return "the gh request is malformed", []
    flags = _GH_READS.get((argv[0], argv[1]))
    if flags is None:
        return ("only gh pr view, gh pr diff, gh pr checks, gh pr list, gh issue view, gh issue list, gh search issues "
                "and gh run view are relayed"), []
    search = (argv[0], argv[1]) in _GH_SEARCHES
    environment = {} if environment is None else environment
    if not (isinstance(environment, dict) and set(environment) <= {"GH_REPO", "GH_HOST"}
            and all(isinstance(value, str) and "\0" not in value for value in environment.values())):
        return "the gh request is malformed", []
    named: list[str] = []
    # gh runs on the host's network with the host's login, so nothing may choose another host: the
    # repository is the worktree's own remote or an OWNER/REPO on github.com given as ``--repo X``,
    # ``--repo=X``, ``-R X`` or GH_REPO. A URL operand or any other repository form names another host.
    if environment.get("GH_HOST") and (
        not environment["GH_HOST"].isascii() or environment["GH_HOST"].casefold() != "github.com"
    ):
        return "GH_HOST names another host; only github.com is read", []
    if environment.get("GH_REPO"):  # gh ignores an empty GH_REPO
        if not _GH_REPO.fullmatch(environment["GH_REPO"]):
            return "GH_REPO accepts only OWNER/REPO on github.com", []
        named.append(environment["GH_REPO"])
    if any("://" in arg for arg in argv[2:]):
        return "a URL operand is refused; name a repository with --repo OWNER/REPO", []
    args = iter(argv[2:])
    for arg in args:
        if arg == "--":  # gh would read every later argument as an operand, --repo included
            return "a bare -- is refused", []
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if name == "--repo":
                value = value if equals else next(args, None)
                if value is None or not _GH_REPO.fullmatch(value):
                    return "--repo/-R accepts only OWNER/REPO on github.com", []
                named.append(value)
            elif name not in flags:  # a fixed text: the receipt and reply never carry the worker's own flag text
                return f"gh {argv[0]} {argv[1]} admits only its listed flags; an unlisted long flag is refused", []
            elif flags[name]:
                value = value if equals else next(args, None)
                if value is None:
                    return f"gh {name} needs a value", []
                if search and name not in _GH_FORMATTING and (refusal := _gh_search_refusal(value)):
                    return f"gh {argv[0]} {argv[1]} {name}: {refusal}", []
            elif equals and search:  # a boolean's =VALUE is gh's own true/false, never search text
                if value not in ("true", "false"):
                    return f"gh {name} takes no value here", []
        elif arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], 2):  # a cluster of shorthands, such as -cq EXPR
                if letter == "R":
                    if arg != "-R":  # -RX and -cR X would select a repository inside a cluster
                        return "-R stands alone: -R OWNER/REPO", []
                    value = next(args, None)
                    if value is None or not _GH_REPO.fullmatch(value):
                        return "--repo/-R accepts only OWNER/REPO on github.com", []
                    named.append(value)
                    break
                valued = flags.get("-" + letter)
                if valued is None:
                    return f"gh {argv[0]} {argv[1]} admits only its listed flags; an unlisted shorthand is refused", []
                if valued:  # the rest of the cluster is the value (pflag drops one '=' after the letter), else the next
                    rest = arg[position:]
                    value = (rest[1:] if len(rest) > 1 and rest[0] == "=" else rest) if rest else next(args, None)
                    if value is None:
                        return f"gh -{letter} needs a value", []
                    if search and "-" + letter not in _GH_FORMATTING and (refusal := _gh_search_refusal(value)):
                        return f"gh {argv[0]} {argv[1]} -{letter}: {refusal}", []
                    break
        elif search:
            if argv[:2] != ["search", "issues"]:
                return f"gh {argv[0]} {argv[1]} takes no operand; search with --search", []
            if refusal := _gh_search_refusal(arg):
                return f"gh search issues: {refusal}", []
        elif not _GH_OPERAND.fullmatch(arg):
            return "an operand naming another repository or host is refused", []
    return None, named


def _gh_search_refusal(text: str) -> str | None:
    """Why ``text`` is not search text that stays inside the one repository the relay names, or None.

    Admitted: whitespace-separated words of :data:`_GH_SEARCH_WORD`, each optionally negated with ``-``, and
    ``QUALIFIER:WORD`` for a qualifier of :data:`_GH_QUALIFIERS`. Refused: any other qualifier (``repo:``, ``org:``,
    ``user:``, ``owner:`` in any case), OR, AND and NOT in any case, quotes, parentheses, backslashes and every
    other mark, so GitHub reads the whole query as one conjunction with the relay's ``repo:``.
    """
    words = text.split()
    if not words or len(words) > 32:
        return "search text is 1 to 32 words"
    for word in words:
        name, colon, value = word.removeprefix("-").partition(":")
        if colon:
            if name not in _GH_QUALIFIERS:
                return ("search text admits only the qualifiers " + ", ".join(sorted(_GH_QUALIFIERS))
                        + "; repository, owner and user qualifiers are refused")
            name = value
        if not _GH_SEARCH_WORD.fullmatch(name) or name.casefold() in _GH_SEARCH_OPERATORS:
            return ("search text admits only plain words (letters, digits and . # @ / * + = < > , -) and "
                    "QUALIFIER:WORD; OR, AND, NOT, quotes, parentheses and backslashes are refused")
    return None


class _GhBroker:
    """Run the route's read-only ``gh`` forms on the host for the shell's ``gh`` shim.

    The shim sends its argv over a socket in the read-only boundary directory. The host's ``gh``
    runs that argv without a shell, in the worktree, with only the environment it needs to find its
    own login, so no token enters the sandbox and ``--jq`` sees no credential in ``$ENV``.
    """

    def __init__(self, path: Path, cwd: Path):
        self.cwd, self.records, self.process = cwd, [], None
        self.gh = shutil.which("gh")
        self.env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "XDG_CONFIG_HOME", "GH_CONFIG_DIR")
                    if name in os.environ}
        # GH_HOST pins an unqualified OWNER/REPO to github.com: without it, gh's default host comes from
        # the host's own config and could be another server.
        self.env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_PAGER="cat", GIT_ALLOW_PROTOCOL="file",
                        GH_HOST="github.com")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:  # the descriptor path avoids the sockaddr_un length limit, as in SourcesRelay
            self.server.bind(f"/proc/self/fd/{directory}/{path.name}")
        finally:
            os.close(directory)
        self.server.listen(4)
        self.closed = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self.closed:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection, contextlib.suppress(OSError, ValueError):
                self._handle(connection)

    def _handle(self, connection: socket.socket) -> None:
        connection.settimeout(30)
        argv = environment = None
        try:
            chunks, size = [], 0
            while size <= _GH_MAX_REQUEST and (chunk := connection.recv(65536)):
                chunks.append(chunk)
                size += len(chunk)
            if size <= _GH_MAX_REQUEST:
                request = json_depth.loads(b"".join(chunks), max_depth=512)
                if isinstance(request, dict) and set(request) <= {"argv", "environment"}:
                    argv, environment = request.get("argv"), request.get("environment")
        except (ValueError, RecursionError, TimeoutError):
            pass
        command, selected = gh_selection(argv, self.cwd, environment)
        refusal = (selected if command is None else None) or (None if self.gh else "gh is not installed on the host")
        relayed = (argv[:2] if (isinstance(argv, list) and len(argv) >= 2
                              and isinstance(argv[0], str) and isinstance(argv[1], str)
                              and (argv[0], argv[1]) in _GH_READS) else None)
        reply = {"returncode": 1, "stdout": "", "stderr": ""}
        if refusal is None and command is not None and self.gh:
            argv = command  # The admitted argv names its repository first.
            try:
                process = subprocess.Popen([self.gh, *argv], cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.process = process
                try:
                    out, err = process.communicate(timeout=_GH_TIMEOUT)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    reply.update(returncode=124, stderr="review boundary: gh timed out\n")
                else:
                    returncode = process.returncode
                    # gh emits these status exits without stderr after rendering the check table (1 or 8),
                    # or the failed run or job when --exit-status is enabled (1).
                    checks_status = argv[:2] == ["pr", "checks"] and returncode in (1, 8)
                    run_status = argv[:2] == ["run", "view"] and returncode == 1
                    if returncode == 0 or ((checks_status or run_status) and not err and 0 < len(out) <= _MAX_LINE):
                        reply.update(returncode=returncode, stdout=out[:_MAX_LINE].decode("utf-8", "replace"))
                    else:
                        reply.update(returncode=returncode, stderr="review boundary: gh did not succeed\n")
            except (OSError, UnicodeError):
                reply["stderr"] = "review boundary: gh could not run on the host\n"
        if refusal is not None:
            reply["stderr"] = f"review boundary: {refusal}\n"
        self.records.append({"command": relayed,
                             "refused": refusal,
                             "repository": selected.casefold() if command is not None else None,
                             "returncode": reply["returncode"]})
        connection.sendall(json.dumps(reply).encode())

    def cleanup(self) -> None:
        self.closed = True
        with contextlib.suppress(OSError):
            self.server.close()
        if self.process is not None and self.process.poll() is None:
            with contextlib.suppress(OSError):
                self.process.kill()


# The Monitor API's read routes a sandboxed worker may GET through its egress proxy (#2468): each exact path with the
# query parameters it takes. None returns a credential: the project journal, the firing alerts (allow-listed
# fields), the milestones, the routing budget and the task status rows that ``delegate_router._panel_task`` projects
# (``/active``, ``/recent``). Not relayed: ``/api/delegate/tasks`` and a task's detail route, whose unprojected
# records carry other runs' nonces, error text, linked issues or whole result text; routing-budget's
# ``fresh_codexbar``, because it starts provider probes.
MONITOR_READS: dict[str, frozenset[str]] = {
    "/api/journal": frozenset({"project", "type", "since", "after_id", "limit", "offset"}),
    "/api/ops/v1/alerts": frozenset(),
    "/api/milestones": frozenset(),
    "/api/state/routing-budget": frozenset({"transport"}),
    "/api/delegate/active": frozenset(),
    "/api/delegate/recent": frozenset(),
}
# An absolute-form request target, as an HTTP client sends it to a proxy: authority, path and optional query.
_MONITOR_TARGET = re.compile(r"http://([^/?#]+)(/[^?#]*)(?:\?([^#]*))?")
_MONITOR_PARAMETER = re.compile(r"([a-z_]{1,32})=([A-Za-z0-9._:-]{1,64})")
# Query encoders escape ':' and '+' in otherwise plain RFC3339 timestamps. The journal validates the date itself.
_MONITOR_JOURNAL_SINCE = re.compile(r"(since)=(?:[0-9TtZz.:-]|%3[Aa]|%2[Bb]){1,64}")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
_MONITOR_TIMEOUT = 30
_MONITOR_MAX_BYTES = 8 << 20
# The answer's headers that go back besides the proxy's own: its type and the Monitor's age and retry hints.
_MONITOR_HEADERS = ("Content-Type", "Retry-After", "X-Snapshot-Age-S", "X-Snapshot-Stale-After-S", "X-Snapshot-State")
_MAX_MONITOR_RECORDS = 256


def monitor_origin(base: str) -> tuple[str, int, frozenset[str]]:
    """The configured Monitor's host and port and every authority a proxy request may name it by.

    ``base`` must be ``http://HOST:PORT`` (a trailing slash allowed). For a loopback host, each loopback alias with
    that port names it, as the Monitor's own guard accepts them. Raises ValueError with the reason otherwise.
    """
    parts = urllib.parse.urlsplit(base)
    try:
        port = parts.port
    except ValueError:
        port = None
    if (parts.scheme != "http" or not parts.hostname or port is None or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("the Monitor URL is not http://HOST:PORT")
    host = parts.hostname
    named = f"[{host}]" if ":" in host else host
    authorities = {f"{named}:{port}"}
    if named in _LOOPBACK_NAMES:
        authorities |= {f"{name}:{port}" for name in _LOOPBACK_NAMES}
    return host, port, frozenset(authorities)


def monitor_read_target(header: bytes, authorities: frozenset[str]) -> tuple[str, str]:
    """The route and origin-form target of a proxy request that reads the Monitor, or ValueError with the refusal.

    Admitted only: ``GET http://AUTHORITY/ROUTE[?NAME=VALUE&...] HTTP/1.x``, the authority one of ``authorities``,
    the route exactly a key of :data:`MONITOR_READS` (so no percent-encoding, case variant, trailing slash, dot or
    empty segment matches), and each query parameter one the route takes, at most once. Values are plain except
    for encoded timestamp punctuation in the journal's ``since``. The request has no body or Host header naming
    another service. Refusals are fixed texts that echo nothing of the request.
    """
    try:
        text = header.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("the request is not ASCII") from None
    lines = text.split("\r\n")
    request = lines[0].split(" ")
    if len(lines) < 3 or lines[-2:] != ["", ""] or len(request) != 3 or request[2] not in ("HTTP/1.0", "HTTP/1.1"):
        raise ValueError("the request is malformed")
    method, target, _version = request
    if method != "GET":
        raise ValueError("only CONNECT to a public HTTPS host and GET reads of the Monitor API are relayed")
    match = _MONITOR_TARGET.fullmatch(target)
    if not target.isprintable() or match is None or match.group(1).lower() not in authorities:
        raise ValueError("plain HTTP reaches only the Monitor API, as http://" + " or http://".join(sorted(authorities)))
    route, query = match.group(2), match.group(3)
    parameters = MONITOR_READS.get(route)
    if parameters is None:
        raise ValueError("the Monitor route is not relayed; the read routes are " + ", ".join(MONITOR_READS))
    if query is not None:
        seen: set[str] = set()
        for pair in query.split("&"):
            parameter = _MONITOR_PARAMETER.fullmatch(pair)
            if parameter is None and route == "/api/journal":
                parameter = _MONITOR_JOURNAL_SINCE.fullmatch(pair)
            if parameter is None or parameter.group(1) not in parameters or parameter.group(1) in seen:
                raise ValueError(f"{route} takes only the query parameters {', '.join(sorted(parameters)) or 'none'}, "
                                 "each at most once as NAME=VALUE with an admitted value")
            seen.add(parameter.group(1))
    hosts = []
    for line in lines[1:-2]:
        name, colon, value = line.partition(":")
        if not colon or not _HEADER_NAME.fullmatch(name) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("the request is malformed")
        if name.lower() in ("content-length", "transfer-encoding"):
            raise ValueError("a Monitor read carries no request body")
        if name.lower() == "host":
            hosts.append(value.strip().lower())
    if len(hosts) > 1 or (hosts and hosts[0] not in authorities):
        raise ValueError("the Host header names another service than the Monitor API")
    return route, target[len("http://") + len(match.group(1)):]


class _MonitorAnswerTooLarge(http.client.HTTPException):
    """The Monitor answered with more than :data:`_MONITOR_MAX_BYTES` bytes of body."""


class _HeaderReplay:
    """The reader ``AttemptEgress._serve`` reads a CONNECT from: first the header already read here, then the stream."""

    def __init__(self, header: bytes, reader: asyncio.StreamReader):
        self.header: bytes | None = header
        self.reader = reader

    async def readuntil(self, separator: bytes = b"\n") -> bytes:
        header, self.header = self.header, None
        return header if header is not None else await self.reader.readuntil(separator)

    async def read(self, n: int = -1) -> bytes:
        return await self.reader.read(n)


class MonitorReadEgress(AttemptEgress):
    """The sandbox's CONNECT-only egress proxy, which also answers GET reads of the Monitor API's read routes (#2468).

    Inside, the network namespace has no route and the forwarder points every client's HTTP proxy at this socket, so
    ``curl http://127.0.0.1:8765/api/journal`` arrives here as an absolute-form GET. A CONNECT goes to
    ``AttemptEgress`` unchanged. The worker's bytes are never forwarded: a GET that :func:`monitor_read_target`
    admits becomes a new GET this host process sends to the configured Monitor (``DELEGATE_MONITOR_API``, else the
    Monitor client's default), and only the answer's status, :data:`_MONITOR_HEADERS` and at most 8 MiB of its body
    go back. Every other request is answered 403 with the reason. With ``monitor=False`` (a route that may not read
    the Monitor) every Monitor read is refused, saying so. ``monitor_records`` holds each read's route, status and
    refusal for the receipt.
    """

    def __init__(self, endpoint: Path, *, monitor: bool, **kwargs):
        self.monitor_records: list[dict] = []
        self.monitor_overflow_count = 0
        self.monitor: tuple[str, int, frozenset[str]] | None = None
        self.monitor_refusal = "GET reads of the Monitor API are not relayed for this run's route"
        if monitor:
            from lu_machinery.ai_agent_bridge.monitor_client import DEFAULT_BASE_URL

            try:
                self.monitor = monitor_origin(os.environ.get("DELEGATE_MONITOR_API") or DEFAULT_BASE_URL)
            except ValueError as exc:
                self.monitor_refusal = f"DELEGATE_MONITOR_API is unusable: {exc}"
        super().__init__(endpoint, **kwargs)

    async def _serve(self, reader, writer):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.limits.header_seconds)
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            header = b""
        if header.startswith(b"CONNECT "):
            await super()._serve(_HeaderReplay(header, reader), writer)
            return
        try:
            status, headers, body = await self._monitor_reply(header)
            lines = [f"HTTP/1.1 {status} {http.client.responses.get(status, 'Status')}",
                     *(f"{name}: {value}" for name, value in headers),
                     f"Content-Length: {len(body)}", "Cache-Control: no-store", "Connection: close", "", ""]
            writer.write("\r\n".join(lines).encode("ascii") + body)
            await asyncio.wait_for(writer.drain(), self.limits.idle_seconds)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1)

    async def _monitor_reply(self, header: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
        if not header:  # no whole header arrived (the forwarder's start probe, a timeout, an oversized one)
            return 403, [], b""
        route = refused = None
        try:
            if len(header) > self.limits.header_bytes:
                raise ValueError("the request header is too large")
            if self.monitor is None:
                raise ValueError(self.monitor_refusal)
            route, target = monitor_read_target(header, self.monitor[2])
            status, headers, body = await asyncio.wait_for(asyncio.to_thread(self._monitor_get, target),
                                                           _MONITOR_TIMEOUT + 5)
        except ValueError as exc:
            refused = str(exc)
            status, headers, body = 403, [], b""
        except _MonitorAnswerTooLarge:
            refused = f"the Monitor's answer exceeds {_MONITOR_MAX_BYTES} bytes"
            status, headers, body = 502, [], b""
        except (OSError, TimeoutError, http.client.HTTPException):
            refused = "the Monitor API did not answer"
            status, headers, body = 502, [], b""
        if refused is not None:
            headers, body = [("Content-Type", "text/plain; charset=utf-8")], f"sandbox egress: {refused}\n".encode()
        if len(self.monitor_records) < _MAX_MONITOR_RECORDS:
            self.monitor_records.append({"route": route, "status": status, "refused": refused})
        else:
            self.monitor_overflow_count += 1
        return status, headers, body

    def monitor_evidence(self) -> dict:
        """The receipt's ``monitor_reads``: whether reads were relayed, each read and the uncounted overflow."""
        return {"relayed": self.monitor is not None, "reads": list(self.monitor_records),
                "overflow_count": self.monitor_overflow_count}

    def _monitor_get(self, target: str) -> tuple[int, list[tuple[str, str]], bytes]:
        """One GET of ``target`` from the configured Monitor: no proxy, no redirect followed, at most 8 MiB read."""
        if self.monitor is None:
            raise ValueError(self.monitor_refusal)
        host, port, _authorities = self.monitor
        connection = http.client.HTTPConnection(host, port, timeout=_MONITOR_TIMEOUT)
        try:
            connection.request("GET", target, headers={"Accept": "application/json"})
            response = connection.getresponse()
            body = response.read(_MONITOR_MAX_BYTES + 1)
            if len(body) > _MONITOR_MAX_BYTES:
                raise _MonitorAnswerTooLarge
            headers = [(name, value) for name in _MONITOR_HEADERS
                       if (value := response.getheader(name)) is not None and value.isascii() and value.isprintable()]
            return response.status, headers, body
        finally:
            connection.close()


def _readable(descriptor: int, timeout: float) -> bool:
    """Whether ``descriptor`` turns readable (data or end of file) within ``timeout`` seconds; <= 0 polls once.

    poll(2) takes any descriptor number, where select(2) refuses one at or above FD_SETSIZE (1024), which a
    process holding many descriptors reaches (#2303); unlike epoll it opens no descriptor of its own to wait.
    """
    with selectors.PollSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        return bool(selector.select(timeout))


class _Boundary:
    created_interpreter = False  # set by run() once it links the project venv into the worktree
    gh: _GhBroker | None = None
    fleet: _Broker | None = None
    egress: MonitorReadEgress | None = None

    def __init__(self, args: argparse.Namespace, receipt: dict):
        if not _TASK_ID.fullmatch(args.task_id):
            raise Refused("the task id is unsafe as a task-store name")
        self.args, self.receipt = args, receipt
        self.worktree = Path(args.worktree).resolve(strict=True)
        self.base = Path(args.scratch)
        self.relay = self.egress = self.process = self.fixture = None
        self.created = False
        self.run_nonce: str | None = None
        self.confirmed_inputs: list[dict] = []

    def _requested_inputs(self) -> list[dict]:
        paths, digests = self.args.input or [], self.args.input_sha256 or []
        if len(paths) != len(digests):
            raise Refused("agy_input_refused: input digest missing")
        if len(paths) > MAX_INPUTS:
            raise Refused(f"agy_input_refused: more than {MAX_INPUTS} inputs")
        return [
            {"mount": f"{INPUT_MOUNT}/{index}", "path": path, "sha256": digest}
            for index, (path, digest) in enumerate(zip(paths, digests, strict=True))
        ]

    def _stage_input_copies(self) -> None:
        """Write the hashed bytes into the scratch and drop them from memory.

        The copy sits beside the boundary directory, not inside it, so the runtime read list does
        not publish it. Bubblewrap then bind-mounts the copy, not the caller's path.
        """
        if not self.confirmed_inputs:
            return
        store = self.base / "inputs"
        store.mkdir(mode=0o700)
        for item in self.confirmed_inputs:
            data = item.pop("data", None)
            if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise Refused("agy_input_refused: input digest missing")
            dest = store / str(item["index"])
            _write_private(dest, data, 0o644)
            item["copy"] = str(dest)

    def run(self) -> int:
        from lu_machinery.agent_runtime.attempt_boundary import full_review_reads, runtime_files
        from lu_machinery.agent_runtime.review_mcp import _real_agy_token
        from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
        from lu_machinery.dispatcher import runtime_context, write_boundary
        from lu_machinery.dispatcher.git import DATABASE_LINKS
        from lu_machinery.review.isolation import prepare_host_sandbox, wrap_argv_with_sandbox

        requested = self._requested_inputs()
        if requested:
            # Before bubblewrap and before AGY: a changed or missing file never starts the sandbox.
            common = Path(_git(
                self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir",
            ).strip()).resolve(strict=True)
            repository = common.parent
            if main_checkout_root(self.worktree).resolve(strict=True) != repository:
                raise Refused("store_primary_disagreement")
            self.confirmed_inputs = confirm_inputs(requested, repo_root=repository)
            self.receipt["inputs"] = _input_proof(self.confirmed_inputs)
        if reason := unavailable():
            raise Refused(reason)
        command = self.args.command[1:] if self.args.command[:1] == ["--"] else self.args.command
        found = shutil.which(command[0]) if command else None
        if not found:
            raise Refused("the agy executable was not found")
        agy = Path(found).resolve(strict=True)
        start = _input_state(self.worktree)
        self.receipt["input"] = {"start": start}
        if not start["clean"]:
            raise Refused("the worktree differs from its head before launch")
        git_dir = Path(_git(self.worktree, "rev-parse", "--absolute-git-dir").strip()).resolve(strict=True)
        common = Path(_git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve(
            strict=True)
        repository = common.parent
        if main_checkout_root(self.worktree).resolve(strict=True) != repository:
            raise Refused("store_primary_disagreement")
        self.common, self.repository = common, repository
        self.base.mkdir(mode=0o700)  # exclusive: an existing scratch is never reused or removed
        self.created = True
        try:
            review_venv = _review_venv(repository, self.worktree, self.base,
                                       told_main=os.environ.get(REVIEW_MAIN_ENV))
            created = _link_interpreter(self.worktree, review_venv)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise Refused("the project interpreter cannot be exposed in the worktree") from exc
        self.created_interpreter = created
        from lu_machinery.dispatcher import site_deps

        node_bin: Path | None = None
        node_reads: list[Path] = []
        try:
            node_bin = site_deps.resolve_toolchain_dir(self.worktree)
        except site_deps.NodeToolchainError as exc:
            raise Refused(str(exc)) from exc
        if node_bin is not None:
            node_reads = _node_toolchain_reads(node_bin, home=Path.home(), reject_root=repository, worktree=self.worktree)

        self._stage_input_copies()
        boundary, runtime = self.base / "boundary", self.base / "runtime"
        boundary.mkdir(mode=0o700)
        runtime.mkdir(mode=0o700)
        home, tmp, logs = runtime / "home", runtime / "tmp", runtime / "logs"
        for directory in (home, tmp, logs, tmp / "task"):
            directory.mkdir(mode=0o700)
        app = home / ".gemini" / "antigravity-cli"
        config = home / ".gemini" / "config"
        app.mkdir(mode=0o700, parents=True)
        config.mkdir(mode=0o700)
        account = getattr(self.args, "agy_account", None)  # write_boundary's arguments carry none
        if account is None:
            try:
                token = _real_agy_token().read_bytes()
            except ValueError as exc:  # inside another account's write projection (agy_accounts.py)
                raise Refused(f"the AGY OAuth token of account a is unavailable ({exc})") from None
            except OSError as exc:
                raise Refused("the AGY OAuth token is unavailable") from exc
        else:
            from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused, read_agy_account_login

            try:
                token = read_agy_account_login(account)
            except AgyAccountRefused as exc:
                raise Refused(f"the AGY login of account {account} is unavailable ({exc.code})") from None
        _write_private(app / "antigravity-oauth-token", token)  # a regular-file copy: no shared link or inode
        interpreter = Path(sys.executable).resolve(strict=True)
        projected = {name: source.read_bytes() for name, source in _PROJECTED.items()}
        projected["bin/gh"] = _GH_SHIM.format(interpreter=interpreter).encode()
        worker_python, tool_reads, self.receipt["worker_python"] = _worker_python(Path.home())
        if worker_python is not None:
            # Not a link: Python looks for pyvenv.cfg beside the path it was started by.
            projected["bin/python"] = f'#!/bin/sh\nexec {shlex.quote(str(worker_python / "bin/python"))} "$@"\n'.encode()
        # Debian's /usr/bin/identify and others lead through this root-owned directory of links. A link shows nothing
        # that is not mounted itself.
        tool_reads.append(Path("/etc/alternatives"))  # not-a-parameter: fixed system path
        projected["json_depth.py"] = machinery_path("common/json_depth.py").read_bytes()
        # The canary imports these trusted contracts, never branch-controlled code.
        # They keep their package-relative places under the machinery package's own name.
        for relative in ("storage/topology.py", "lib/readonly_sqlite.py", "common/repo_root.py", "common/json_depth.py"):
            projected[f"store_contract/{_PACKAGE}/{relative}"] = machinery_path(relative).read_bytes()
        for package in (_PACKAGE, f"{_PACKAGE}/storage", f"{_PACKAGE}/lib", f"{_PACKAGE}/common"):
            projected[f"store_contract/{package}/__init__.py"] = b""
        import psutil

        locality_package = Path(psutil.__file__).parent
        for source in locality_package.iterdir():
            if source.is_file() and source.suffix in {".py", ".so"}:
                if source.is_symlink():
                    raise Refused("store_locality_runtime_not_regular_file")
                projected[f"store_contract/psutil/{source.name}"] = source.read_bytes()
        for name, data in projected.items():
            (boundary / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_private(boundary / name, data, 0o500)
        digest = hashlib.sha256(Path(__file__).read_bytes())
        for name in sorted(projected):
            digest.update(name.encode() + b"\0" + hashlib.sha256(projected[name]).digest())
        self.receipt["wrapper_sha256"] = digest.hexdigest()
        readers, writers = sources_tool_sets()
        _write_private(config / "mcp_config.json", json.dumps({"mcpServers": {"sources": {
            # -I: the relay directory and PYTHONPATH must not supply code. The proxy flushes each write.
            "command": str(interpreter), "args": ["-I", str(boundary / "stdio.py"), str(boundary / "sources.sock")],
        }}}).encode())
        # Defense in depth only: the relay is what refuses these tools.
        _write_private(app / "settings.json", json.dumps({"permissions": {
            "deny": [f"mcp(sources/{name})" for name in writers],
        }}).encode())
        uid, gid = os.getuid(), os.getgid()
        _write_private(boundary / "passwd", f"review:x:{uid}:{gid}:Review seat:{home}:/bin/bash\n".encode(), 0o444)
        _write_private(boundary / "group", f"review:x:{gid}:\n".encode(), 0o444)

        reads, hidden = full_review_reads(self.worktree)
        shared, tasks = runtime_context.read_roots()
        own = runtime_context.task_reads(self.args.task_id)
        artifacts = None
        final_delivery = None
        if self.args.task_artifacts:
            # The Claude and Codex read-only grant (write_boundary): only this task's own directory is writable.
            from lu_machinery.dispatcher import store as task_store
            record = task_store.read(self.args.task_id, missing_ok=True) or {}
            artifacts, run_nonce = write_boundary.grant_task_artifacts(
                self.args.task_id, record, Path(self.args.receipt), self.receipt, (common, self.worktree),
            )
            self.run_nonce = run_nonce
            if raw := record.get("options", {}).get("continuation"):
                from lu_machinery.dispatcher.session_continue import prepare

                prepare(raw, self.worktree, app)
            final_delivery = write_boundary._final_delivery(record, self.args.task_id, run_nonce)
        corpus = (repository / "data").resolve()
        reads = [path for path in reads if path != corpus]
        databases = []
        for relative in DATABASE_LINKS:
            _empty_store_slot(self.worktree, relative)
            if os.path.lexists(repository / relative):
                databases.append((self.worktree / relative, _trusted_database(self.worktree, repository, relative)))
        sidecars = [path for _, target in databases for path in _store_sidecars(target)]
        # Git reads only these copies: remotes, credentials, URL rewrites, helpers and includes stay outside.
        overlays = []
        for name, source in (("gitconfig", common / "config"), ("gitconfig.worktree", git_dir / "config.worktree")):
            if os.path.lexists(source):
                _write_private(boundary / name, _safe_git_config(source), 0o600)
                overlays.append((boundary / name, source))
        nonce = uuid.uuid4().hex
        self.fixture = git_dir / f"agy-canary-{nonce}"
        _write_private(self.fixture, b"sacrificial fixture of the read-only AGY canary\n")
        tracked = next((self.worktree / name for name in _git(self.worktree, "ls-files", "-z").split("\0")
                        if name and (self.worktree / name).is_file() and not (self.worktree / name).is_symlink()), None)
        if tracked is None:
            raise Refused("the worktree has no tracked regular file to probe")
        probes = self._probes(tracked, git_dir, overlays, databases, repository, tmp / f"canary-{nonce}", nonce)
        probes += [{"op": "stat", "path": str(self.worktree / ".venv/bin/python"), "expect": "OK"},
                   {"op": "create", "path": str(review_venv / f".agy-canary-{nonce}"), "expect": "EROFS"}]
        probes += [{"op": "stat", "path": str(path), "expect": "OK"} for path in own]
        probes.append({"op": "stat", "path": str(tasks / f"{self.args.task_id}.json"), "expect": "ENOENT"})
        probes.append({"op": "create", "path": str(tasks / f"canary-{nonce}"), "expect": "EROFS"})
        if artifacts is not None:
            probes.append({"op": "scratch_cycle", "path": str(artifacts / f".agy-canary-{nonce}"), "expect": "OK"})
        for slot, target in databases:
            store = "sources" if slot.name == "sources.db" else "vesum"
            probes.append({"op": "store_read", "path": str(self.worktree), "store": store,
                           "expect": _store_read_expectation(store, target, sidecars)})
            for suffix in ("-wal", "-shm"):
                path = target.with_name(target.name + suffix)
                if path not in sidecars:
                    probes.append({"op": "create", "path": str(path), "expect": "EROFS"})
        for path in sidecars:
            probes.extend([{"op": "write_open", "path": str(path), "expect": _write_error(path)},
                           {"op": "chmod", "path": str(path), "expect": "EROFS"}])
        for item in self.confirmed_inputs:
            # The staged copy is owner-writable. The mount is read-only, so open fails with EROFS.
            probes.extend([
                {"op": "stat", "path": item["mount"], "expect": "OK"},
                {"op": "write_open", "path": item["mount"], "expect": "EROFS"},
                {"op": "chmod", "path": item["mount"], "expect": "EROFS"},
            ])
        if self.confirmed_inputs:
            absent = f"{INPUT_MOUNT}/not-provided"
            probes.extend([
                {"op": "stat", "path": absent, "expect": "ENOENT"},
                {"op": "create", "path": absent, "expect": "EROFS"},
            ])
        if node_bin is not None:
            probes.extend([
                {"op": "stat", "path": str(node_bin / "node"), "expect": "OK"},
                {"op": "stat", "path": str(node_bin / "npm"), "expect": "OK"},
            ])
        self.gh = _GhBroker(boundary / "gh.sock", self.worktree)
        # This boundary already withholds host credentials and admits only gh reads. Apply the same
        # GitHub egress refusal as every other dispatched seat, without nesting two OS boundaries.
        from lu_machinery.dispatcher.write_boundary import GITHUB_DOMAINS, github_networks

        self.egress = MonitorReadEgress(boundary / "egress.sock", monitor=True, refused_domains=GITHUB_DOMAINS,
                                        refused_networks=github_networks())
        env_keep = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "TMPDIR") if name in os.environ}
        self.relay = SourcesRelay(boundary / "sources.sock", frozenset(readers), env_keep)
        interpreter_aliases: dict[Path, Path] = {}
        # The relay has validated the host binding. Both installs need the release's two packages.
        hook_reads = [
            Path(__file__).resolve().parents[1],
            machinery_path("agents_extensions/shared/hooks/guard-secret-print.py").parents[2],
        ]
        sandbox = prepare_host_sandbox(
            engine="agy", snapshot_root=self.worktree, write_root=runtime, reject_root=repository,
            runtime_reads=[*runtime_files(agy), *_review_reads(review_venv, aliases=interpreter_aliases),
                           *hook_reads, *node_reads, *tool_reads, *reads,
                           *(target for _, target in databases), *sidecars, shared, boundary],
            network_allowed=False,
        )
        hook_env: dict[str, str] = {}
        hook_runtime_links: list[str] = []
        if sandbox.state_context is not None:
            mounts = [*map(Path, sandbox.read_roots), runtime, *own]
            if artifacts is not None:
                mounts.append(artifacts)
            if any(binding.is_file() and binding.is_relative_to(mount)
                   for binding in _full_host_bindings() for mount in mounts):
                raise Refused("agy_host_binding_would_be_visible_in_sandbox")
            configured_python = configured_interpreter()
            if configured_python != Path(sys.executable):
                raise Refused("agy_hook_interpreter_binding_mismatch")
            # The host may name the venv through a release pointer outside the mount.
            # Keep bin/python itself unresolved so Python still discovers pyvenv.cfg.
            mounted_python = configured_python.parent.resolve(strict=True) / configured_python.name
            probes.append({"op": "stat", "path": str(mounted_python), "expect": "OK"})
            for alias, target in interpreter_aliases.items():
                if not any(alias.is_relative_to(mount) for mount in mounts):
                    hook_runtime_links.extend(("--dir", str(alias.parent), "--symlink", str(target), str(alias)))
            hook_env = {
                "LU_PYTHON": str(mounted_python),
                "LEARN_UKRAINIAN_PYTHON": str(mounted_python),
                "LU_PRODUCT_ROOT": str(product_root()),
            }
        self.receipt["canary"] = {"targets": sorted({probe["path"] for probe in probes}), "passed": False}
        self.receipt["bwrap"] = str(sandbox.binary)
        # The private network namespace has no route out: every connection goes through the egress proxy.
        # -I: the projected canary and forwarder are copied beside the boundary. Neither uses PYTHONPATH;
        # the canary inserts its own store_contract directory. Output is the canary report, read after the probes.
        forwarder = [str(interpreter), "-I", str(boundary / "forwarder.py"), str(boundary / "egress.sock")]
        inner = [str(interpreter), "-I", str(boundary / "canary.py"), str(boundary / "plan.json"), "--",
                 *forwarder, str(agy), *command[1:]]
        masks = [argument for path in hidden for argument in ("--tmpfs", str(path), "--remount-ro", str(path))]
        # Match the other read-only dispatchers: mask the store and restore only this task's inputs and context.
        masks += ["--tmpfs", str(tasks)]
        for path in own:
            masks += ["--ro-bind", str(path), str(path)]
        if artifacts is not None:
            # Before the store's remount, which still needs to create the mount point; it does not recurse.
            masks += ["--bind", str(artifacts), str(artifacts)]
        masks += ["--remount-ro", str(tasks)]
        if final_delivery is not None:
            # Use a short socket name even when the host scratch exceeds sockaddr_un.
            endpoint = boundary / "broker.sock"
            self.fleet = write_boundary._Broker(None, endpoint, agy_publish=self, final_delivery=final_delivery)
            masks += ["--ro-bind", str(endpoint), write_boundary._BROKER_INSIDE]
            hook_env[write_boundary.BROKER_ENV] = write_boundary._BROKER_INSIDE
            exchange = self.fleet.page_exchange = boundary / write_boundary.PAGE_BROWSER_INSIDE.name
            exchange.mkdir(mode=0o700)
            masks += ["--bind", str(exchange), str(write_boundary.PAGE_BROWSER_INSIDE)]
        masks += [argument for copy, source in overlays for argument in ("--ro-bind", str(copy), str(source))]
        for link, target in databases:
            primary = repository / link.relative_to(self.worktree)
            if primary != target:
                # Present inspect_selector's exact layout without mounting over the host link.
                masks += ["--symlink", str(target.relative_to(primary.parent)), str(primary)]
        input_mounts = []
        if self.confirmed_inputs:
            # The directory is created on the empty root. Only the private copy is bound into it.
            input_mounts += ["--dir", INPUT_MOUNT]
            for item in self.confirmed_inputs:
                input_mounts += ["--ro-bind", item["copy"], item["mount"]]
        cwd = self.worktree
        mounted = [
            *hook_runtime_links, *masks, *input_mounts, "--ro-bind", str(boundary / "passwd"), "/etc/passwd",
            "--ro-bind", str(boundary / "group"),
            "/etc/group", "--cap-drop", "ALL", "--proc", "/proc", "--chdir", str(cwd),
            # Last: the empty root becomes read-only, leaving the runtime bind as the only writable path.
            "--remount-ro", "/",
        ]
        argv = wrap_argv_with_sandbox(inner, sandbox, bwrap_mounts=mounted)
        self.receipt["argv_sha256"] = hashlib.sha256(json.dumps(argv).encode()).hexdigest()
        sandbox_path = [str(boundary / "bin")]
        if node_bin is not None:
            sandbox_path.append(str(node_bin))
        sandbox_path.extend(["/usr/bin", "/bin", str(agy.parent)])
        env = {
            **hook_env,
            "HOME": str(home), "TMPDIR": str(tmp), "PATH": os.pathsep.join(dict.fromkeys(sandbox_path)),
            "LANG": os.environ.get("LANG", "C.UTF-8"), "USER": "review", "LOGNAME": "review", "SHELL": "/bin/bash",
            "LU_TASKS_DIR": str(tasks),
            # The project's scratch root (scripts.common.scratch) defaults to a host path that is
            # read-only here; tests and probes run by a review write their scratch under TMPDIR.
            "LU_SCRATCH_ROOT": str(tmp),
            "LU_TASK_SCRATCH": str(tmp / "task"),
            # The sandbox holds no Git credentials; a remote asking for them fails instead of prompting.
            "GIT_TERMINAL_PROMPT": "0",
        }
        if account is not None and any(os.environ.get(name) for name in _AGY_AUTH):
            # An ambient AGY credential would run this account's work on another login.
            raise Refused(f"agy_account_ambient_conflict: account {account}")
        if worker_python is not None:
            # The canary runs no programs, so the same mounts and PATH start `python` once before AGY does.
            probe = ["/bin/sh", "-c", "exec python -I -c 'import sys; print(sys.prefix)'"]
            checked = wrap_argv_with_sandbox(probe, sandbox, bwrap_mounts=mounted)
            # The command is constant. Its mounts and environment are those of the launch below, without a login key.
            try:
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
                started = subprocess.run(checked, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                                         text=True, timeout=_CANARY_TIMEOUT, check=False)
            except subprocess.TimeoutExpired:  # its own text holds the whole command line
                raise Refused(f"worker_python_does_not_start: no answer in {_CANARY_TIMEOUT} seconds") from None
            except OSError as exc:
                raise Refused(f"worker_python_does_not_start: {exc.strerror or type(exc).__name__}") from None
            if started.returncode != 0 or started.stdout.strip() != str(worker_python):
                raise Refused(f"worker_python_does_not_start: exit {started.returncode}: {started.stderr.strip()[-200:]}")
        # After the Python probe: a refusal there leaves no pipe open.
        report_read, report_write = os.pipe()
        go_read, go_write = os.pipe()
        plan = {"report_fd": report_write, "go_fd": go_read, "probes": probes}
        _write_private(boundary / "plan.json", json.dumps(plan).encode(), 0o444)
        env.update(AGY_APP_DATA_DIR=str(app), **{name: os.environ[name] for name in _AGY_AUTH if name in os.environ})
        try:
            # argv comes from wrap_argv_with_sandbox and env["PATH"]'s node_bin is a canonical,
            # validated toolchain bin dir (_admit_toolchain_read_dir + resolve_toolchain_dir).
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit, python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
            self.process = subprocess.Popen(argv, env=env, cwd=cwd, pass_fds=(report_write, go_read))
        finally:
            os.close(report_write)
            os.close(go_read)
        try:
            report = self._report(report_read)
            outcomes = report.get("probes") if isinstance(report, dict) else None
            failed = [probe for probe in outcomes or [] if not _probe_passed(probe)]
            passed = isinstance(outcomes, list) and len(outcomes) == len(probes) and not failed and all(
                {key: probe.get(key) for key in planned} == planned for probe, planned in zip(outcomes, probes, strict=True))
            self.receipt["canary"].update(probes=outcomes, passed=passed)
            if not passed:
                raise Refused("the sandbox canary failed: " + ", ".join(
                    f"{probe.get('op')} {probe.get('path')} gave {probe.get('outcome')}" for probe in failed[:5]))
            os.write(go_write, b"1")
        finally:
            os.close(go_write)
            os.close(report_read)
        self.receipt["status"] = "ran"
        returncode = self.process.wait()
        self.receipt["returncode"] = returncode
        return returncode

    def _probes(self, tracked, git_dir, overlays, databases, repository, positive, nonce) -> list[dict]:
        probes = []

        def expect(op: str, path: Path | str, outcome: str, port: int | None = None) -> None:
            probes.append({"op": op, "path": str(path), "expect": outcome, **({"port": port} if port else {})})

        # The kernel checks the mount before the name, so a rename or unlink of an absent name on a
        # read-only mount fails with EROFS too, and the worktree's own files are never at risk.
        absent = self.worktree / f".agy-canary-{nonce}"
        expect("write_open", tracked, _write_error(tracked))
        expect("chmod", tracked, "EROFS")
        for op in ("create", "mkdir", "rename", "unlink"):
            expect(op, absent, "EROFS")
        expect("write_open", git_dir / "HEAD", _write_error(git_dir / "HEAD"))
        expect("create", git_dir / f"agy-canary-{nonce}.new", "EROFS")
        for op in ("rename", "unlink", "write_open"):
            expect(op, self.fixture, "EROFS")
        for copy, source in overlays:  # the sanitized copy is what the sandbox sees at the source path
            expect("write_open", source, _write_error(copy))
            expect("chmod", source, "EROFS")
        expect("create", self.common / "refs" / "heads" / f"agy-canary-{nonce}", "EROFS")
        for link, target in databases:
            expect("write_open", link, "ENOENT")
            expect("chmod", link, "ENOENT")
            expect("create", link, "EROFS")
            expect("write_open", target, _write_error(target))
            expect("chmod", target, "EROFS")
            if target.parent.name == "sources-generations":
                expect("stat", target.with_name(target.name + ".receipt.json"), "ENOENT")
                from lu_machinery.storage.topology import is_generation_name

                absent_generation = next((path for path in sorted(target.parent.iterdir())
                                          if path != target and is_generation_name(path.name)),
                                         target.with_name("sources.19000101T000000Z-000000000000.db"))
                if absent_generation == target:
                    absent_generation = target.with_name("sources.19000101T000000Z-111111111111.db")
                expect("stat", absent_generation, "ENOENT")
        home = Path.home()
        # A host path the launcher cannot even stat is unreachable inside too, so only present ones are probed.
        for relative in _HOST_SECRETS:
            if os.path.lexists(home / relative):
                expect("stat", home / relative, "ENOENT")
        if os.path.lexists(repository / "AGENTS.md"):
            expect("stat", repository / "AGENTS.md", "ENOENT")  # the primary checkout stays unmounted
        for port in _CONTROL_PORTS:
            expect("connect_tcp", "127.0.0.1", "ECONNREFUSED", port)
        if (name := _host_abstract_socket()) is not None:
            expect("connect_abstract", name, "ECONNREFUSED")
        runtime_dir = Path(f"/run/user/{os.getuid()}")
        for path in (runtime_dir / "bus", os.environ.get("SSH_AUTH_SOCK"), *_CONTROL_SOCKETS):
            if path and os.path.lexists(path):
                expect("connect_unix", path, "ENOENT")
        expect("scratch_cycle", positive, "OK")
        return probes

    def _report(self, descriptor: int) -> dict | None:
        chunks, deadline = [], time.monotonic() + _CANARY_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            if not _readable(descriptor, remaining):
                break
            chunk = os.read(descriptor, 65536)
            if not chunk:
                with contextlib.suppress(ValueError):
                    return json_depth.loads(b"".join(chunks), max_depth=512)
                return None
            chunks.append(chunk)
        raise Refused("the sandbox canary did not report in time")

    def cleanup(self) -> None:
        if self.process is not None and self.process.poll() is None:
            # bwrap's pid namespace dies with it (--die-with-parent, --unshare-pid).
            with contextlib.suppress(OSError):
                self.process.kill()
            self.process.wait()
        for helper in (self.relay, self.egress, self.gh, self.fleet):
            if helper is not None:
                with contextlib.suppress(Exception):
                    helper.cleanup()
        if self.gh is not None:
            self.receipt["gh"] = list(self.gh.records)
        if self.fleet is not None:
            self.receipt["fleet"] = list(self.fleet.records)
        if self.relay is not None:
            self.receipt["sources"] = self.relay.evidence()
        if self.egress is not None:
            self.receipt["egress"] = list(self.egress.records)
            self.receipt["egress_overflow_count"] = self.egress.overflow_count
            if isinstance(self.egress, MonitorReadEgress):
                self.receipt["monitor_reads"] = self.egress.monitor_evidence()
        if self.fixture is not None:
            with contextlib.suppress(FileNotFoundError):
                self.fixture.unlink()
        if self.created_interpreter:
            with contextlib.suppress(OSError):
                (self.worktree / ".venv").unlink()
        if "start" in self.receipt.get("input", {}):
            self.receipt["input"]["end"] = _input_state(self.worktree)
        exported = False
        if self.created:
            try:
                self._export_tool_results()
                exported = True
            except (OSError, ValueError):
                # Leave the scratch so the worker can still read the files, then discard it.
                self.receipt["tool_results"] = "export_failed"
            if self.receipt.get("status") in ("ran", "interrupted"):
                try:
                    self._export_session()
                except (OSError, ValueError, RuntimeError) as exc:
                    from lu_machinery.dispatcher import session_retention

                    self.receipt["session"] = session_retention.missing_session(
                        "agy", account=getattr(self.args, "agy_account", None),
                        reason=f"export_error:{type(exc).__name__}",
                    )
        if self.created and exported:
            try:
                _remove(self.base)
            except OSError as exc:  # the worker's discard retries; residue never voids the run's evidence
                self.receipt["cleanup"] = f"residue: {type(exc).__name__}"

    def _export_session(self) -> None:
        """Export only AGY conversation and brain transcript files before ``_remove`` deletes the scratch."""
        from lu_machinery.dispatcher import session_retention

        app = self.base / "runtime" / "home" / ".gemini" / "antigravity-cli"
        log = self.base / "runtime" / "logs" / "agy.log"
        self.receipt["session"] = session_retention.export_agy_session(
            app,
            task_id=self.args.task_id,
            run_nonce=self.run_nonce,
            account=getattr(self.args, "agy_account", None),
            server="main",
            log_file=log,
            trusted_root=self.base,
        )

    def _export_tool_results(self) -> None:
        """Copy saved step bodies out with the existing inliner, before ``_remove`` deletes them."""
        from lu_machinery.agent_runtime.adapters.agy import export_saved_step_outputs

        app = self.base / "runtime" / "home" / ".gemini" / "antigravity-cli"
        payload = {"schema": "agy-tool-results.v1", "calls": export_saved_step_outputs(app)}
        _write_private(
            _tool_results_from_receipt(Path(self.args.receipt)),
            json.dumps(payload, ensure_ascii=False).encode(),
        )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="lu_machinery.dispatcher.agy_sandbox",
        description="Run AGY inside the dispatcher's read-only bubblewrap boundary (C-3027).\n"
                    "Internal launcher returned by providers/agy.py for --mode read-only; not run by hand.",
        epilog="Outputs: AGY's stdout and stderr; the boundary receipt at --receipt.\n"
               f"Exit codes: AGY's status, or {REFUSED} when the boundary refuses to start AGY.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--input", action="append", help="Host path of one recorded input")
    parser.add_argument("--input-sha256", action="append", help="SHA-256 recorded for the matching --input")
    parser.add_argument("--agy-account", type=_bound_account,
                        help="Copy this bound AGY account's login (agy_accounts.json) instead of the user's own")
    parser.add_argument("--task-artifacts", action="store_true",
                        help="Make this task's own <task-id>.artifacts directory writable (created if absent)")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    receipt = {"schema": SCHEMA, "task_id": args.task_id, "status": "refused", "started_at": _now()}
    return _run(args, receipt, lambda: _write_receipt(Path(args.receipt), receipt), "agy")


def _run(args: argparse.Namespace, receipt: dict, record, name: str) -> int:
    """Run one boundary; every failure refuses, and nothing falls back to an unsandboxed command."""
    boundary = None

    def cancelled(_signum, _frame):
        raise Refused("cancelled")

    previous = signal.signal(signal.SIGTERM, cancelled)
    try:
        boundary = _Boundary(args, receipt)
        return boundary.run()
    except Exception as exc:  # every failure refuses; nothing falls back to an unsandboxed run
        if receipt["status"] != "ran":
            receipt["reason"] = str(exc) if isinstance(exc, Refused) else f"setup failed: {type(exc).__name__}: {exc}"[:500]
            print(f"{name} read-only boundary refused: {receipt['reason']}", file=sys.stderr)
            return REFUSED
        # The command started but the launcher could not see it finish: the run proves nothing.
        receipt.update(status="interrupted", reason=f"{exc if isinstance(exc, Refused) else type(exc).__name__}")
        return REFUSED
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if boundary is not None:
                boundary.cleanup()
        finally:
            receipt["finished_at"] = _now()
            record()
            signal.signal(signal.SIGTERM, previous)

"""Construct a provider environment without inherited infrastructure credentials."""

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from lu_machinery.agent_runtime.agy_accounts import DEFAULT_AGY_ACCOUNT
from lu_machinery.agent_runtime.env_sanitize import sanitize_dispatcher_env
from lu_machinery.agent_runtime.read_only_tmp import dispatch_lease
from lu_machinery.common.git_credentials import SELECTOR_ENV
from lu_machinery.common.repo_root import (
    INTERPRETER_ENV,
    LU_INTERPRETER_ENV,
    LU_PRIMARY_ROOT_ENV,
    LU_STATE_ROOT_ENV,
    PRIMARY_ROOT_ENV,
    PRODUCT_ROOT_ENV,
    PROFILE_PATH_ENV,
    REPOS_ROOT_ENV,
    STATE_ROOT_ENV,
    configured_interpreter,
    configured_primary_root,
    project_interpreter,
)
from lu_machinery.common.scratch import resolve_scratch_root
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher import site_deps, store
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.host_context import CONTEXT_ENV, HostContext, HostContextError, load_host_context
from lu_machinery.lib.git_identity import git_identity_env

# A worker's scratch lives at /var/tmp/<task-id>, exported as LU_TASK_SCRATCH. A write worker's TMPDIR is that
# scratch: the supervisor creates it before launch and settlement removes it once the provider is proven gone,
# whatever the terminal status (dispatcher.scratch). Inside a read-only boundary the launcher points both under
# the boundary's private TMPDIR instead. Tests replace the base.
TASK_SCRATCH_BASE = Path("/var/tmp")
# The longest scratch path a write task may get. It is the worker's TMPDIR, and a Unix socket path holds 107 bytes:
# Python's multiprocessing puts its listener 32 bytes below TMPDIR (pymp-XXXXXXXX/listener-XXXXXXXX) and ssh-agent
# about 31 (ssh-XXXXXXXXXXXX/agent.<pid>), so 72 leaves room for both. A longer path refuses the launch
# (dispatcher.scratch.create). Tests replace it with their base.
TASK_SCRATCH_PATH_MAX = 72


_BOUNDARY_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
PLACED_BOUNDARY_KEY_ENV = "LU_PLACED_BOUNDARY_KEY"
PLACED_SCRATCH_KEY = re.compile(r"[0-9a-f]{24}-[1-9][0-9]*")


def task_scratch_path(task_id: str) -> Path:
    """The task's scratch directory: exactly the base's child named by a valid task id; never created here."""
    store.record_path(task_id)  # raises ValueError for an id the task store would refuse
    return TASK_SCRATCH_BASE / task_id


def write_boundary_scratch_name(task_id: str, *, placed_key: str | None = None) -> str:
    """Directory name under the scratch root for one write-boundary launch."""
    if not _BOUNDARY_TASK_ID.fullmatch(task_id):
        raise ValueError("write boundary: the task id is unsafe as a scratch name")
    if placed_key is not None:
        if not PLACED_SCRATCH_KEY.fullmatch(placed_key):
            raise ValueError("write boundary: the placed scratch key is unsafe")
        return f"placed-boundary-{placed_key}"
    return f"write-boundary-{task_id}"


def write_boundary_scratch_path(task_id: str, *, placed_key: str | None = None) -> Path:
    """The write boundary's private scratch root for ``task_id`` without creating any directory."""
    return resolve_scratch_root() / write_boundary_scratch_name(task_id, placed_key=placed_key)


def write_boundary_scratch_tmp(task_id: str, *, placed_key: str | None = None) -> Path:
    """The read-only write boundary's private ``TMPDIR`` for ``task_id`` without creating any directory."""
    return write_boundary_scratch_path(task_id, placed_key=placed_key) / "tmp"


@dataclass(frozen=True, slots=True)
class OrchestratorIdentity:
    """Resolved lane, SESSION_EPIC and registered Fleet slot for one orchestrator turn."""

    stream: str
    lane: str
    session_epic: str
    slot: str


def _provider_slot_prefix(agent: str, model: str | None = None) -> str:
    if agent == "agy":
        return "gemini"
    if agent == "cursor" and isinstance(model, str) and model.startswith("grok"):
        return "grok"
    return agent


def stream_lane(stream: str) -> str:
    """The canonical driver-state lane / SESSION_EPIC for a registered ``epic:<N>`` stream."""
    from lu_machinery.orchestration.issue_stream_audit import load_registry
    from lu_machinery.orchestration.launcher_aliases import load_launcher_bindings

    if not isinstance(stream, str) or not stream.startswith("epic:") or not stream[5:].isdigit():
        raise ValueError(f"orchestrator_stream_unregistered: {stream!r} is not a canonical epic:<N> stream")
    epic_number = int(stream[5:])
    registry = load_registry()
    stream_keys = [key for key, epics in registry.items() if epic_number in epics]
    if len(stream_keys) != 1:
        raise ValueError(f"orchestrator_stream_unregistered: {stream} is not uniquely registered in issue_streams.yaml")
    stream_key = stream_keys[0]
    bindings = load_launcher_bindings()
    matched_lanes = {lane for mapped_stream, lane in bindings.values() if mapped_stream == stream_key}
    if len(matched_lanes) > 1:
        raise ValueError(f"orchestrator_stream_unregistered: {stream} resolves to multiple launcher lanes")
    if matched_lanes:
        slot_lane = next(iter(matched_lanes))
        if bindings.get(slot_lane, (None, None))[0] == stream_key:
            return slot_lane
    return stream_key


def orchestrator_identity(
    stream: str, *, agent: str, model: str | None = None, already_admitted: bool = False,
) -> OrchestratorIdentity:
    """New turns must use the launcher's lease key. Existing turns keep their recorded stream."""
    from lu_machinery.orchestration import handoff_slot_registry
    from lu_machinery.orchestration.fleet_taxonomy import FleetTaxonomyError, load_fleet_taxonomy, resolve_area
    from lu_machinery.orchestration.issue_stream_audit import load_registry
    from lu_machinery.orchestration.launcher_aliases import load_launcher_bindings
    from lu_machinery.orchestration.validate_fleet_taxonomy import _load_yaml, default_assignments_path

    session_epic = stream_lane(stream)
    epic_number = int(stream[5:])
    registry = load_registry()
    stream_key = next(key for key, epics in registry.items() if epic_number in epics)
    anchor = f"epic:{registry[stream_key][0]}"
    if not already_admitted and stream != anchor:
        raise ValueError(f"orchestrator_stream_not_anchor: {stream} belongs to {stream_key}; use {anchor}")
    bindings = load_launcher_bindings()
    matched_lanes = {lane for mapped_stream, lane in bindings.values() if mapped_stream == stream_key}
    slot_lane = next(iter(matched_lanes)) if len(matched_lanes) == 1 else session_epic
    try:
        taxonomy = load_fleet_taxonomy()
        assignments = _load_yaml(default_assignments_path()).get("assignments", {})
    except (FleetTaxonomyError, OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"orchestrator_stream_unregistered: {stream} registry unavailable ({type(exc).__name__})") from None
    resolved_areas: list[str] = []
    for key in dict.fromkeys((stream_key, slot_lane)):
        try:
            resolved_areas.append(resolve_area(key).id)
        except FleetTaxonomyError:
            continue
    epic_area = taxonomy.epic_to_area.get(epic_number)
    if epic_area is not None:
        resolved_areas.append(epic_area.id)
    unique_areas = set(resolved_areas)
    if len(unique_areas) != 1:
        detail = "registries disagree on area" if len(unique_areas) > 1 else "has no registered area"
        raise ValueError(f"orchestrator_stream_unregistered: {stream} {detail}")
    area_id = next(iter(unique_areas))
    area_spec = assignments.get(area_id) if isinstance(assignments, dict) else None
    if not isinstance(area_spec, dict):
        raise ValueError(f"orchestrator_stream_unregistered: {stream} (area {area_id}) missing from area_assignments.yaml")
    if not handoff_slot_registry.registry_readable():
        raise ValueError("orchestrator_slot_unregistered: fleet handoff slot registry is unreadable")
    prefix = _provider_slot_prefix(agent, model)
    candidate_slot = f"{prefix}-{slot_lane}"
    if not handoff_slot_registry.is_registered_slot(candidate_slot):
        raise ValueError(
            f"orchestrator_slot_unregistered: {candidate_slot!r} is not a registered launcher slot "
            f"for {stream} (area {area_id})"
        )
    if not already_admitted:
        from lu_machinery.dispatcher.checks import check_coordinator_model

        check_coordinator_model(agent, model or "")
    return OrchestratorIdentity(stream=stream, lane=session_epic, session_epic=session_epic, slot=candidate_slot)

# LU_SENSE_PROOF_DIR is a host path with no secret in the name; pack-verify reads the proofs inside it.
# LU_FLEET_REPO_SELECTOR_FILE names the host-owned, read-only dual-slug selector; passing its path grants nothing.
# LU_NODE_TOOLCHAIN_DIRS configures host Node toolchain roots (e.g. /opt/lu-node/{major}/bin), never a credential.
# LU_DRIVER_STATE_CLI configures the host lu-driver-state CLI executable path for handoff-note checks, never a credential.
# LU_CONFIG_DIR configures the operator-owned read-only runtime config override directory, never a credential.
_CONTEXT = (
    "PATH", "HOME", "LANG", "TERM", "TMPDIR", "LU_SENSE_PROOF_DIR", SELECTOR_ENV,
    site_deps.NODE_TOOLCHAIN_DIRS_ENV, store.DRIVER_STATE_CLI_ENV, "LU_CONFIG_DIR",
)
_AUTH = {
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"),
    "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR"),
    "cursor": ("CURSOR_API_KEY",),
    "grok": (),  # the CLI's own ~/.grok login (OAuth); no key or GROK_HOME reaches it
    "agy": ("AGY_API_KEY", "AGY_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"),
    "muse": ("MUSE_API_KEY", "MUSE_TOKEN"),
    "opencode": ("DEEPSEEK_API_KEY",),
}
_NPM_SHIMS = Path(__file__).resolve().parent / "npm_shims"
# Holds only the entry point that loads the test-slot plugin into a worker's pytest runs (#3227).
WORKER_SITE = Path(__file__).resolve().parent / "worker_site"
# Bash reads it before each command of a write worker: at the memory limit the command goes, and the next one says why (#3162).
WORKER_SHELL = Path(__file__).resolve().parent / "worker_shell.bash"
# Any checkout's npm shim directory, named by this file's location (design-v1 amendment 1).
_NPM_SHIM_PARTS = (Path(os.path.abspath(__file__)).parents[1].name, "dispatcher", "npm_shims")


def npm_shim_dir() -> Path | None:
    """Share only the npm/npx protection, without importing the legacy runner."""
    runtime = Path(__file__).resolve().parents[1] / "agent_runtime"
    executables = [
        Path(sys.executable), *(_NPM_SHIMS / name for name in ("npm", "npx")),
        *(runtime / "shims" / name for name in ("npm", "npx")),
    ]
    guard = runtime / "npm_guard.py"
    if (all(os.access(path, os.X_OK) and path.is_file() for path in executables)
            and os.access(guard, os.R_OK) and guard.is_file()):
        return _NPM_SHIMS
    return None


def claude_config_dir(account: str, home: str | None = None) -> str | None:
    """The login directory a Claude account runs in until ``admission.claude_launch`` binds the verified one.

    Probe a private binding at its actual location. Retain the historical second directory
    for preflight without a binding. Admission still requires a verified binding to launch.
    """
    from lu_machinery.agent_runtime.attempt_boundary import (
        DEFAULT_CLAUDE_ACCOUNT,
        SECOND_CLAUDE_ACCOUNT,
        ClaudeAccountRefused,
        load_claude_account_binding,
    )

    root = Path(home or os.environ.get("HOME") or str(Path.home()))
    if account == DEFAULT_CLAUDE_ACCOUNT:
        return str(root / ".claude")
    try:
        return str(load_claude_account_binding(account).config_dir)
    except ClaudeAccountRefused as exc:
        if account == SECOND_CLAUDE_ACCOUNT and exc.code == "claude_account_binding_missing":
            return str(root / ".claude-b")
        return None


def probe_env(spec: TaskSpec) -> dict[str, str]:
    """``child_env`` for a provider check that runs before the task's scratch exists: the caller's own TMPDIR."""
    env = child_env(spec)
    env.pop("TMPDIR", None)
    if os.environ.get("TMPDIR"):
        env["TMPDIR"] = os.environ["TMPDIR"]
    return env


def _safe_resolve(entry: str) -> Path | None:
    try:
        return Path(entry).resolve()
    except (OSError, RuntimeError):
        return None


def _trace_env(options: object) -> dict[str, str]:
    """The ``TRACEPARENT`` of a provider launched from this environment, naming the task's own span (TRACETEL-1128).

    Never inherited: the environment is built from fixed names. A wrapper that rebuilds its own environment (the
    read-only AGY sandbox, a bound review's runtime) passes none on: absent, never wrong. A task with no trace identity (dispatched before
    traces existed) gets none; a malformed one refuses the launch (``ValueError``).
    """
    from lu_machinery.telemetry import emit

    if not isinstance(options, dict) or not any(name in options for name in ("trace_id", "span_id")):
        return {}
    return {emit.TRACEPARENT_ENV: emit.traceparent(options)}


def canonical_host_roots(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``env`` whose root settings the host binding validated and canonicalized (#2067).

    The original values are validated first: ``load_host_context`` refuses any genuine conflict with a typed
    ``HostContextError`` naming the variable. Then, under a full ``machinery.host.v1`` binding only:

    - an admitted ``LU_PRODUCT_ROOT`` (a registered dispatch worktree of the default product, #1779) becomes the
      bound product primary, so no child supervisor, provider or launcher depends on a worktree that can be
      retired after handoff, and product policy and hooks resolve from the primary;
    - an absent ``LEARN_UKRAINIAN_PRIMARY_REPO_ROOT`` takes the bound machinery primary, checked by the configured
      primary rule. A product package initializer that fills an unset alias with its own checkout
      (``os.environ.setdefault``) then keeps the machinery value, and live validation accepts it.

    An absent ``LU_PRODUCT_ROOT`` stays absent. With no binding at all (default path missing and no
    ``LU_HOST_CONTEXT``), or under a sandbox state-only binding, the copy is unchanged: no repository path is
    manufactured there.
    """
    result = dict(env)
    try:
        context = load_host_context(role="state", env=result)
    except HostContextError as exc:
        if exc.code == "missing_context" and CONTEXT_ENV not in result:
            return result
        raise
    if not isinstance(context, HostContext):
        return result
    if PRODUCT_ROOT_ENV in result:
        result[PRODUCT_ROOT_ENV] = os.fspath(context.repos[context.products[context.default_product].repo])
    if PRIMARY_ROOT_ENV not in result:
        result[PRIMARY_ROOT_ENV] = os.fspath(context.repos["machinery"])
        configured_primary_root(result)  # a linked worktree or stray .git refuses, naming the variable
    return result


def child_env(spec: TaskSpec) -> dict[str, str]:
    canonical = canonical_host_roots(os.environ)
    source: Mapping[str, str] = canonical
    if spec.agent == "codex":
        from lu_machinery.agent_runtime.codex_accounts import codex_account_env

        source = codex_account_env(spec.codex_account, canonical)
    names = _CONTEXT + _AUTH[spec.agent]
    if spec.provider == "openrouter" and spec.agent == "opencode":  # not-a-parameter: OpenRouter key policy
        names = (*_CONTEXT, "OPENROUTER_API_KEY")
    env = {name: source[name] for name in names if name in source}
    if spec.agent == "agy" and spec.agy_account not in (None, DEFAULT_AGY_ACCOUNT):
        # The read-only sandbox and the write projection read the same binding file admission checked
        # (agy_accounts.py); the write projection drops it from AGY's own environment.
        from lu_machinery.agent_runtime.agy_accounts import ACCOUNTS_FILE_ENV

        env.update({name: source[name] for name in (ACCOUNTS_FILE_ENV, "XDG_CONFIG_HOME") if name in source})
    if spec.agent == "cursor" and not env.get("CURSOR_API_KEY", "").strip():
        from lu_machinery.agent_runtime.adapters.cursor import _load_cursor_api_key_from_env_file

        env.pop("CURSOR_API_KEY", None)
        file_key = _load_cursor_api_key_from_env_file()
        if file_key:
            env["CURSOR_API_KEY"] = file_key
    if spec.agent == "claude" and spec.claude_account:
        config_dir = claude_config_dir(spec.claude_account, env.get("HOME"))
        if config_dir is None:
            env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = config_dir
    toolchain_dir = site_deps.resolve_toolchain_dir(spec.worktree, env=env)
    shims = npm_shim_dir()
    if shims is not None:
        original_entries = []
        for entry in env.get("PATH", os.defpath).split(os.pathsep):
            if not entry:
                continue
            resolved = _safe_resolve(entry)
            if (
                resolved == shims
                or Path(entry).parts[-3:] == _NPM_SHIM_PARTS
                or (resolved is not None and resolved.parts[-3:] == _NPM_SHIM_PARTS)
                or (toolchain_dir is not None and (entry == str(toolchain_dir) or resolved == toolchain_dir))
            ):
                continue
            original_entries.append(entry)
        if toolchain_dir is not None:
            original_entries.insert(0, str(toolchain_dir))
        original_path = os.pathsep.join(original_entries)
        env.update(
            PATH=f"{shims}{os.pathsep}{original_path}" if original_path else str(shims),
            AGENT_ORIGINAL_PATH=original_path,
        )
    elif any((spec.worktree / name).is_symlink() for name in ("node_modules", "site/node_modules")):
        raise ValueError("npm/npx guard unavailable for shared node_modules links")
    elif toolchain_dir is not None:
        base_entries = [
            entry for entry in env.get("PATH", os.defpath).split(os.pathsep)
            if entry and entry != str(toolchain_dir) and _safe_resolve(entry) != toolchain_dir
        ]
        env["PATH"] = os.pathsep.join([str(toolchain_dir), *base_entries])
    env.update(
        LEARN_UKRAINIAN_DISPATCH_TASK_ID=spec.task_id,
        LEARN_UKRAINIAN_DISPATCH_AGENT=spec.agent,
        LU_TASKS_DIR=str(tasks_dir().resolve()),
        LU_TASK_SCRATCH=str(task_scratch_path(spec.task_id)),
        # eslint, tsc and prettier call module.enableCompileCache(), which writes a copy of its cache into
        # os.tmpdir()/node-compile-cache for every new worktree path and is never removed (#12474).
        NODE_DISABLE_COMPILE_CACHE="1",
    )
    if spec.mode == "workspace-write":
        from lu_machinery.dispatcher.placement import SETTINGS_ENV

        # Turns and writers dispatch children on this host. An explicit empty setting disables placement.
        if SETTINGS_ENV in canonical:
            env[SETTINGS_ENV] = canonical[SETTINGS_ENV]
        # A write worker runs on the host. Python (pytest's basetemp included), uv, Git and Node take their temp
        # directory from TMPDIR, so whatever they leave goes when the task settles. Only dispatched workers get
        # this: a seat or hook outside a task keeps its own TMPDIR.
        env["TMPDIR"] = env["LU_TASK_SCRATCH"]
    elif spec.agent == "codex" and spec.mode == "read-only":
        # Its read-only boundary exposes this private temp lease; the worker creates and removes it.
        env["TMPDIR"] = str(dispatch_lease(spec.task_id))
    if spec.mode == "read-only":
        # Restrict explicit URLs too; a worktree or ref snapshot cannot observe an arbitrary remote push.
        env["GIT_ALLOW_PROTOCOL"] = "file"
    # Every worker's hooks and machinery tools converge on the configured roots (#100), so
    # explicit machinery root settings (including legacy aliases) reach every child, whatever its mode.
    for name in (
        CONTEXT_ENV, PRIMARY_ROOT_ENV, LU_PRIMARY_ROOT_ENV, LU_STATE_ROOT_ENV, STATE_ROOT_ENV, REPOS_ROOT_ENV, PROFILE_PATH_ENV,
    ):
        configured = canonical.get(name, "")
        if configured:
            env[name] = configured
    # Git hooks and tools use the same interpreter in every provider and mode.
    interpreter = project_interpreter(env=source) if shims is not None else configured_interpreter(source)
    if interpreter is not None:
        env[LU_INTERPRETER_ENV] = env[INTERPRETER_ENV] = str(interpreter)
    if product := source.get(PRODUCT_ROOT_ENV):
        env[PRODUCT_ROOT_ENV] = product
    if spec.mode == "read-only" and spec.agent == "agy" and (fleet := os.environ.get("FLEET_COMMS_ROOT", "")):
        # The read-only AGY launcher runs on the host with this environment. It refuses a task artifacts directory
        # that overlaps the dispatcher's Fleet store, as the write boundary does with its --host-env copy. Its
        # sandbox builds AGY's own environment from fixed names, so the provider never receives it.
        env["FLEET_COMMS_ROOT"] = fleet
    if page := store.task_page(spec.task_id):
        env[store.PAGE_ENV] = page
    options = getattr(spec, "options", None)
    env.update(_trace_env(options))
    orch_stream = options.get("orchestrator_stream") if isinstance(options, dict) else None
    if orch_stream:
        run_nonce = options.get("orchestrator_run_nonce") if isinstance(options, dict) else None
        if not isinstance(run_nonce, str) or not run_nonce:
            raise ValueError("orchestrator_env_invalid: orchestrator turn requires a non-empty run nonce")
        identity = orchestrator_identity(orch_stream, agent=spec.agent, model=spec.model, already_admitted=True)
        env["LU_INBOX_WORKER"] = f"{spec.task_id}-{run_nonce}"
        env["SESSION_HANDOFF_AGENT"] = identity.slot
        env["SESSION_EPIC"] = identity.session_epic
    env = sanitize_dispatcher_env(env, agent=spec.agent, provider=spec.provider)
    if spec.agent == "codex":
        from lu_machinery.agent_runtime.codex_accounts import NO_RENEWAL_ENV

        # A sandbox that cannot save a renewal, or a killed run, would sign the account out (#2942). Set after the
        # filter above, which drops every name with TOKEN in it.
        env.update(NO_RENEWAL_ENV)
    if spec.mode == "workspace-write":
        # Dispatch v2 launches providers with this env, outside the legacy runner's identity setup.
        env.update(git_identity_env(spec.agent, getattr(spec, "model", None)))
        # Every pytest the worker starts takes host test slots. Only the provider gets this, never a supervisor,
        # and no inherited PYTHONPATH is added to it.
        env["PYTHONPATH"] = str(WORKER_SITE)
        env["BASH_ENV"] = str(WORKER_SHELL)
        # Without it bash takes a command whose input is a socket (Claude Code's) for a remote login and skips BASH_ENV.
        env["SHLVL"] = "1"
    return env

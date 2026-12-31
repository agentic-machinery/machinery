"""Launch protections the legacy launcher applied: Claude account and systemd placement.

These helpers retain the account and placement contracts used by dispatch v2 (C-2188 unit D).
"""

import contextlib
import functools
import logging
import math
import os
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from lu_machinery import host_context
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import providers, store
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration import dispatch_isolation
from lu_machinery.orchestration.task_record_store import REVIEW_TASK_FLAG_FIELDS

WORKER_MEM_CAP_MODES = frozenset({"read-only", "workspace-write", "danger", "orchestrator"})
ENV_WORKER_MEM_CAP_GIB = "DISPATCH_WORKER_MEM_CAP_GIB"
ENV_WORKER_MEM_CAP_BY_MODE: dict[str, str] = {
    "read-only": "DISPATCH_WORKER_MEM_CAP_READ_ONLY_GIB",
    "workspace-write": "DISPATCH_WORKER_MEM_CAP_WORKSPACE_WRITE_GIB",
    "danger": "DISPATCH_WORKER_MEM_CAP_DANGER_GIB",
    "orchestrator": "DISPATCH_WORKER_MEM_CAP_ORCHESTRATOR_GIB",
}
_WORKER_MEM_CAP_MAX_GIB = 1024.0
_GIB = 1024**3


@contextlib.contextmanager
def record_refusal(args, agent: str, reason: StartRefusal, *, task_id: str | None = None, hold: dict | None = None,
                   trace: dict | None = None, refusal_reason: store.RefusalReason | None = None,
                   observation: dict | None = None, submission=None):
    """Keep an operational admission refusal while preserving the CLI error and its exit code.

    ``trace`` is the dispatch's trace identity; the refusal record carries it (TRACETEL-1128 Slice 3).
    ``submission`` (``queue.Submission``) turns a host-capacity refusal into a queued start, which is no refusal and
    leaves no refusal record (#2996). A queued start's final refusal is recorded once, under its own task id.
    """
    try:
        yield
    except (OSError, ValueError, subprocess.SubprocessError) as refusal_exc:
        if agent in providers.PROVIDERS and not (args.dry_run or args.print_advisory_binding):
            admission_record = getattr(refusal_exc, "admission_record", None)
            diagnostic = getattr(refusal_exc, "refusal_reason", None)
            if not isinstance(diagnostic, store.RefusalReason):
                diagnostic = refusal_reason
            if submission is not None and submission.refused(refusal_exc, reason, diagnostic, hold):
                raise
            try:
                store.record_admission_refusal(
                    task_id or args.task_id,
                    agent,
                    vars(args),
                    reason,
                    hold=hold,
                    detail=str(refusal_exc),
                    refusal_reason=diagnostic,
                    admission=admission_record if isinstance(admission_record, dict) else None,
                    trace=trace, observation=observation,
                )
            except (OSError, store.TaskRecordError) as exc:
                logging.getLogger(__name__).warning("could not record pre-start refusal: %s", type(exc).__name__)
        raise


def review_typed(record: dict) -> bool:
    """True when a PR target or any review flag types this task as a review (``delegate._dispatch_is_review_typed``).

    v2 has no ``--review``/``--type`` flags; ``--risk`` is stored as ``review_risk`` and a bound
    review id as ``review_attempt``.
    """
    return any(
        record.get(name) not in (None, False, "", [])
        for name in REVIEW_TASK_FLAG_FIELDS
    )


def codex_account(agent: str, explicit: str | None) -> dict:
    """Resolve the label and refuse ambient conflicts before creating any task or worktree."""
    import os

    from lu_machinery.agent_runtime.codex_accounts import (
        CodexAccountRefused,
        codex_account_env,
        resolve_dispatch_codex_account,
    )

    if agent != "codex":
        if explicit is not None:
            raise CodexAccountRefused("codex_account_seat_unsupported")
        return {}
    label, _source = resolve_dispatch_codex_account(explicit)
    codex_account_env(label, os.environ)
    return {"codex_account": label}


def agy_account(agent: str, explicit: str | None, *, mode: str | None, model: str | None,
                review: bool = False, paced: bool = False, provider: str | None = None) -> dict:
    """The AGY account fields of a dispatch, checked before any task or worktree exists.

    While the fleet has one AGY account (no agy_accounts.json) an unlabelled AGY dispatch records no
    label, so its record is unchanged. Account ``b`` runs read-only and workspace-write work on any AGY
    model, and reviews in read-only mode only. A native turn explicitly pinned to b uses the
    same projection as a native write. A pace candidate also arrives as a label, but is never a pin.
    An account ``a`` dispatch from inside that projection is refused.
    """
    import os

    from lu_machinery.agent_runtime.agy_accounts import (
        DEFAULT_AGY_ACCOUNT,
        AgyAccountRefused,
        agy_account_env,
        agy_accounts_configured,
        default_state_projected,
        resolve_dispatch_agy_account,
    )

    if agent != "agy":
        if explicit is not None:
            raise AgyAccountRefused("agy_account_seat_unsupported")
        return {}
    if explicit in (None, DEFAULT_AGY_ACCOUNT) and default_state_projected():
        # Inside account b's write projection the user's own AGY path holds b's login: an account a run started
        # there (a review, a bound attempt, a native write) would run on b. Refused, as is an unreadable mount table.
        raise AgyAccountRefused("agy_account_projected_state")
    label, source = resolve_dispatch_agy_account(explicit)
    if label == DEFAULT_AGY_ACCOUNT and default_state_projected():
        raise AgyAccountRefused("agy_account_projected_state")
    if explicit is None and source == "builtin" and not agy_accounts_configured():
        return {}
    if label != DEFAULT_AGY_ACCOUNT:
        if review and mode != "read-only":
            # A review on b runs in the read-only sandbox, which copies b's login into its private home.
            raise AgyAccountRefused("agy_account_review_unsupported")
        if mode == "orchestrator":
            from lu_machinery.review.model_catalog import routing_model

            if explicit != "b" or paced or model != routing_model("execution_routing", "agy_turn") or provider is not None:
                raise AgyAccountRefused("agy_account_mode_unsupported")
            if default_state_projected():
                raise AgyAccountRefused("agy_account_projected_state")
            mode = "workspace-write"
        if mode not in ("read-only", "workspace-write"):
            raise AgyAccountRefused("agy_account_mode_unsupported")
        agy_account_env(label, os.environ)
        if mode == "workspace-write":
            from lu_machinery.dispatcher import agy_sandbox

            if agy_sandbox.account_unavailable() is not None:
                raise AgyAccountRefused("agy_account_write_unavailable")
        if _agy_pool_held(label, model):
            raise AgyAccountRefused("agy_account_pool_held")
    return {"agy_account": label}


def _agy_pool_held(label: str, model: str | None) -> bool:
    """Whether the bound drain plan closes the pool this AGY account's run of ``model`` draws (``conserve``, #2216).

    The dispatch meter applies a closure to write-capable runs only (``dispatch_admission._meter_defer``); a
    bound account's read-only runs are held here the same way, pins included, and its writes are held here too.
    An unreadable budget, like an unreadable meter reading, holds nothing.
    """
    from lu_machinery.agent_runtime.agy_accounts import agy_pool
    from lu_machinery.dispatcher import pool_selector
    from lu_machinery.fleet import credit_lane

    try:
        budget = pool_selector.read_budget()  # nothing checks a read-only run's pool again
    except Exception:
        return False
    pools = budget.get("pools")
    pool = pools.get(agy_pool(label, model)) if isinstance(pools, dict) else None
    return credit_lane.plan_closed({"pool_pace": pool if isinstance(pool, dict) else {}})


def claude_account(agent: str, explicit: str | None) -> dict:
    """The resolved account fields recorded by dispatch v2.

    A claude request resolves its label from ``--claude-account``, the default-account file, then
    the built-in default, and verifies a non-default label's binding and credential sources before
    any worktree exists; a refusal, an unknown label included (``claude_account_unknown``), raises
    ``ValueError`` with the legacy ``ClaudeAccountRefused`` code. Another seat may not name a
    non-default account (``claude_account_seat_unsupported``) and records none. A non-default label
    loads none of its login directory's user settings (:func:`claude_launch`), recorded as
    ``claude_account_user_scope_omitted`` (#10619).
    """
    from lu_machinery.agent_runtime.attempt_boundary import (
        CLAUDE_ACCOUNT_KEY,
        CLAUDE_ACCOUNT_SOURCE_KEY,
        CLAUDE_API_KEY_ACCOUNT_LABELS,
        DEFAULT_CLAUDE_ACCOUNT,
        ClaudeAccountRefused,
        resolve_claude_account_label,
        resolve_dispatch_claude_account,
        verify_claude_account,
    )

    try:
        if agent != "claude":
            if resolve_claude_account_label(explicit) != DEFAULT_CLAUDE_ACCOUNT:
                raise ClaudeAccountRefused("claude_account_seat_unsupported")
            # v2 never reselects a claude reviewer for another seat, so no other seat reads the account file.
            return {}
        # ``claude_account_lane.resolve_route_account(explicit, strict=True)`` without a recorded
        # label (v2 has no --force-new re-run): flag, default-account file, built-in default.
        label, source = resolve_dispatch_claude_account(explicit)
        if label in CLAUDE_API_KEY_ACCOUNT_LABELS:
            from datetime import UTC, datetime

            from lu_machinery.api.lane_health import exhausted_claude_accounts

            if label in exhausted_claude_accounts(store.tasks_dir(), datetime.now(UTC)):
                raise store.RefusalError(store.RefusalReason.CREDIT_EXHAUSTED, "CLAUDE_ACCOUNT_REFUSED: credit_exhausted")
        binding = verify_claude_account(label)
    except ClaudeAccountRefused as exc:
        raise ValueError(f"CLAUDE_ACCOUNT_REFUSED: {exc.code}") from None
    fields = {CLAUDE_ACCOUNT_KEY: label, CLAUDE_ACCOUNT_SOURCE_KEY: source}
    if binding is not None:  # v2 launches no sealed review attempt, so every labelled run omits the user scope
        fields["claude_account_user_scope_omitted"] = True
    return fields


def default_account(agent: str) -> tuple[str, str]:
    """The label and source an unpinned dispatch gets without pace: runtime config override, default file, else built in."""
    if agent == "claude":
        from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused, resolve_dispatch_claude_account

        try:
            return resolve_dispatch_claude_account(None)
        except ClaudeAccountRefused as exc:
            raise ValueError(f"CLAUDE_ACCOUNT_REFUSED: {exc.code}") from None
    if agent == "agy":
        from lu_machinery.agent_runtime.agy_accounts import resolve_dispatch_agy_account

        return resolve_dispatch_agy_account(None)
    from lu_machinery.agent_runtime.codex_accounts import resolve_dispatch_codex_account

    return resolve_dispatch_codex_account(None)


def account_refusal(agent: str, model: str, label: str, record: dict) -> str | None:
    """Why ``label`` cannot run this dispatch now, or ``None``: the gates a pinned label meets.

    The pace choice (:mod:`lu_machinery.dispatcher.pool_pace`) applies these before it ranks a
    label, so it never picks an account the same dispatch could not pin: the binding and its
    credential sources, an API-key route (paid runs are always pinned: Claude kk and szb, Codex
    api and b-api), the plan and model pauses, the credit period and a recent rate limit.
    Admission checks the chosen label again.
    """
    from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS, resolve_codex_account_label
    from lu_machinery.dispatcher import headroom, host_admission

    review = review_typed(record) or bool(record.get("risk"))
    try:
        if agent == "codex" and resolve_codex_account_label(label) not in CODEX_SUBSCRIPTION_ACCOUNTS:
            return "api_key_label"
        if agent == "claude":
            fields = claude_account(agent, label)
            fields["claude_account_source"] = "pace"
            if claude_budget(label, None) is not None:
                return "api_key_label"
        elif agent == "agy":
            fields = agy_account(agent, label, mode=record.get("mode"), model=model, paced=True,
                                 review=review)
        else:
            fields = codex_account(agent, label)
        candidate = {**record, **fields}
        headroom.check_plan(agent, model, candidate, review=review)
        host_admission.check_credit(agent, model, fields.get("codex_account"))
        headroom.check_runtime(agent, model, codex_account=fields.get("codex_account"),
                               agy_account=fields.get("agy_account"))
    except Exception as exc:  # every gate's refusal excludes the label; its text is value-free
        return f"{type(exc).__name__}: {str(exc)[:200]}"
    return None


def claude_budget(label: str | None, requested: str | None) -> float | None:
    """The spend cap in USD of a dispatch on ``label``, or ``None`` for a subscription label.

    An API-key label always has one (configured amount, or the lower ``--max-budget-usd``); a dispatch
    without a resolvable cap raises ``ValueError`` naming the account, before any worktree exists.
    """
    from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused, resolve_claude_budget_usd

    try:
        return resolve_claude_budget_usd(label, requested)
    except ClaudeAccountRefused as exc:
        raise ValueError(f"CLAUDE_ACCOUNT_REFUSED: {exc.code} (account {label})") from None


def claude_launch(spec, invocation, *, writer: bool = False):
    """Serialize a labelled status check with renewal. Never weaken the guard to accept token changes."""
    from lu_machinery.agent_runtime.attempt_boundary import (
        DEFAULT_CLAUDE_ACCOUNT,
        ClaudeAccountRefused,
        load_claude_account_binding,
    )
    from lu_machinery.agent_runtime.codex_accounts import _login_lock
    from lu_machinery.dispatcher.write_boundary import BROKER_ENV

    try:
        if spec.agent == "claude" and spec.claude_account not in (None, DEFAULT_CLAUDE_ACCOUNT):
            binding = load_claude_account_binding(spec.claude_account)
            if binding.api_key:
                return _claude_launch(spec, invocation, writer=False)
            login = binding.config_dir
        elif (spec.agent == "claude" and spec.claude_account in (None, DEFAULT_CLAUDE_ACCOUNT)
              and (writer or invocation.env.get(BROKER_ENV))):
            env = invocation.env
            login = Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME") or Path.home()) / ".claude")
            if not os.path.lexists(login / ".credentials.json"):
                return invocation
        else:
            return _claude_launch(spec, invocation, writer=False)
        with _login_lock(login) as lock:
            return _claude_launch(spec, invocation, writer=writer, lock=lock)
    except ClaudeAccountRefused as exc:
        raise ValueError(f"CLAUDE_ACCOUNT_REFUSED: {exc.code}") from None
    except OSError:
        raise ValueError("CLAUDE_ACCOUNT_REFUSED: claude_account_config_dir_unavailable") from None


def _claude_launch(spec, invocation, *, writer: bool, lock: int | None = None):
    """Bind a labelled Claude run to its verified login, at the launch boundary (#10619).

    Composes the legacy worker-side checks (``adapters/claude.py`` ``_claude_account_binding`` and
    ``_verified_labelled_launch``) over the v2 environment: the binding is verified again in the
    supervisor and its login directory becomes ``CLAUDE_CONFIG_DIR``; ``claude auth status``, run
    with the launch's own ``--settings``, ``--setting-sources project,local``, working directory and
    environment, must report the bound subscription login and nothing else, so a checkout setting
    such as ``apiKeyHelper`` refuses (``claude_account_auth_method_conflict``); the inputs must not
    change while verified and no machine policy may exist. The returned argv runs the CLI behind
    the legacy launch guard, which recomputes the inputs digest in the spawned process. A default
    subscription shares the timer’s verified access view. A refusal raises ``ValueError`` with the code.

    An API-key label (C-2643) runs the same way, except that the run's one ``--settings`` (repeats
    are last-wins) becomes the bound directory's own ``settings.json``, whose key helper is then
    the run's only credential; the background denies it replaces are also in ``--disallowedTools``.
    ``auth status`` must report that helper and nothing else, and the file is bound by the digest.
    """
    from lu_machinery.agent_runtime.adapters import claude as adapter
    from lu_machinery.agent_runtime.attempt_boundary import (
        CLAUDE_AUTH_API_KEY_HELPER,
        CLAUDE_AUTH_SUBSCRIPTION_LOGIN,
        DEFAULT_CLAUDE_ACCOUNT,
        ClaudeAccountRefused,
        _claude_oauth_record,
        note_claude_account_verified,
        refuse_claude_machine_policy,
        resolve_claude_account_label,
        verify_claude_account,
    )
    from lu_machinery.agent_runtime.codex_accounts import _claude_owner, _prove_claude_login, claude_worker_access
    from lu_machinery.agent_runtime.env_sanitize import (
        claude_access_record,
        claude_credential_fingerprint,
        claude_fingerprints_match,
        claude_labelled_inputs_digest,
        claude_login_credential_fingerprint,
        claude_writer_config,
    )
    from lu_machinery.dispatcher.types import Invocation
    from lu_machinery.dispatcher.write_boundary import BROKER_ENV
    from lu_machinery.review.isolation import ReviewIsolationError

    if spec.agent != "claude":
        return invocation
    try:
        label = resolve_claude_account_label(spec.claude_account)
        if label == DEFAULT_CLAUDE_ACCOUNT:
            if lock is not None:
                env = invocation.env
                login = Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME") or Path.home()) / ".claude")
                selected = _claude_oauth_record(Path(".credentials.json"), dir_fd=lock)
                if not selected or not os.path.samestat(os.fstat(lock), (Path.home() / ".claude").stat()):
                    raise ClaudeAccountRefused("claude_account_unverified")
                account = _claude_owner(label, lock)
                _prove_claude_login(selected[1], account)
                access_dir = claude_worker_access(login, lock, account["accountUuid"], selected[1])
                if writer:
                    claude_writer_config(env, login, access_dir, default=True)
            return invocation
        binding = verify_claude_account(label)
        if binding is None:  # only the default label verifies without a binding
            raise ClaudeAccountRefused("claude_account_default_has_no_binding")
        login_dir = str(binding.config_dir)
        env = {**invocation.env, "CLAUDE_CONFIG_DIR": login_dir}
        argv = invocation.argv
        index = argv.index("--settings") + 1
        if binding.api_key:
            argv = [*argv[:index], str(binding.config_dir / "settings.json"), *argv[index + 1:]]
        settings = argv[index]
        sources = argv[argv.index("--setting-sources") + 1]
        if sources != adapter.LABELLED_ACCOUNT_SETTING_SOURCES:
            raise ClaudeAccountRefused("claude_account_settings_changed")

        def digest(projected: str | None = None, view: str | None = None) -> str:
            return claude_labelled_inputs_digest(
                login_dir=login_dir, cwd=spec.worktree, settings=settings, setting_sources=sources, environ=env,
                projected_credential=projected, projected_login_dir=view,
            )

        verified = digest()
        projected = None
        selected = None
        if not binding.api_key and (writer or env.get(BROKER_ENV)):
            # Bind the actual record the boundary will project. The full record still has to
            # match the one classified by the provider, before and after the status probes.
            if lock is None or not os.path.samestat(os.fstat(lock), binding.config_dir.stat()):
                raise ClaudeAccountRefused("claude_account_settings_changed")
            selected = _claude_oauth_record(Path(".credentials.json"), dir_fd=lock)
            if not selected or not claude_fingerprints_match(claude_credential_fingerprint(selected[1]), binding.credential):
                raise ClaudeAccountRefused("claude_account_settings_changed")
        adapter._verify_labelled_auth_method(
            (argv[0],), settings, cwd=spec.worktree, env=env, login_dir=login_dir, api_key=binding.api_key
        )
        # An API key has no login credential; its helper is bound by the digest of its settings file.
        if not claude_fingerprints_match(digest(), verified) or not (
            binding.api_key
            or claude_fingerprints_match(claude_login_credential_fingerprint(login_dir), binding.credential)
        ):
            raise ClaudeAccountRefused("claude_account_settings_changed")
        refuse_claude_machine_policy()
        if selected is not None and lock is not None and binding.account_uuid:
            access_dir = claude_worker_access(binding.config_dir, lock, binding.account_uuid, selected[1])
            launch_env = env.copy()
            view = claude_writer_config(launch_env, binding.config_dir, access_dir, default=False) if writer else None
            projected = digest(claude_credential_fingerprint(claude_access_record(selected[1])), view)
            if not claude_fingerprints_match(digest(), verified):
                raise ClaudeAccountRefused("claude_account_settings_changed")
            env = launch_env
        note_claude_account_verified(
            label, CLAUDE_AUTH_API_KEY_HELPER if binding.api_key else CLAUDE_AUTH_SUBSCRIPTION_LOGIN
        )
    except ReviewIsolationError as exc:
        code = str(exc).removeprefix("attempt_claude_auth_")
        raise ClaudeAccountRefused(f"claude_account_credentials_{code}") from None
    guarded = [sys.executable, "-I", "-c", adapter._LAUNCH_GUARD_CODE, projected or verified]
    return Invocation([*guarded, "--", *argv], invocation.stdin, env, invocation.final_file)


class LaunchRefused(ValueError):
    """No supervisor was started, or its start was ambiguous and must not be retried.

    ``never_started`` is True only for a refusal the launch raised before any process of it was started
    (``dispatch_isolation.LaunchNotStarted``).
    """

    def __init__(self, message: str, fields: dict, *, never_started: bool = False):
        super().__init__(message)
        self.fields = fields
        self.never_started = never_started


def is_managed_host() -> bool:
    """Whether this host carries the managed host binding (``host_context.DEFAULT_PATH``).

    Standalone checkouts and CI lack ``/etc/machinery/host.v1.json`` and return False.
    Any non-ENOENT error while inspecting the default binding fails closed to True.
    """
    try:
        info = os.lstat(host_context.DEFAULT_PATH)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISCHR(info.st_mode):
        try:
            null = os.stat("/dev/null")
            if stat.S_ISCHR(null.st_mode) and info.st_rdev == null.st_rdev:
                return False
        except OSError:
            return True
    return True


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r} is not allowed")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _validate_cap_gib(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name}={value!r} must be a positive finite number of GiB")
    num = float(value)
    if num <= 0.0 or num > _WORKER_MEM_CAP_MAX_GIB:
        raise ValueError(f"{name}={value!r} must be > 0 and <= {_WORKER_MEM_CAP_MAX_GIB:g} GiB")
    return num


def _parse_cap_env_float(name: str, raw: str) -> float:
    try:
        parsed = float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} must be a positive finite number of GiB") from None
    return _validate_cap_gib(name, parsed)


def load_worker_memory_caps_gib(env: Mapping[str, str] | None = None) -> dict[str, float]:
    """Load effective per-mode worker memory caps in GiB from ``admission_limits.json`` plus env overrides.

    Caps must be strictly positive finite numbers; a malformed limits file keeps the last good caps, and
    any other bad value raises ``ValueError`` so admission and launch fail closed.
    """
    from lu_machinery.orchestration import dispatch_admission

    live = env is None
    source: Mapping[str, str] = os.environ if live else env  # type: ignore[assignment]
    section = dispatch_admission.limits_section(source)
    caps: dict[str, float] = {
        str(mode): _validate_cap_gib(f"admission.worker_mem_cap_gib.{mode}", value)
        for mode, value in section["worker_mem_cap_gib"].items()
    }
    env_names = (ENV_WORKER_MEM_CAP_GIB, *ENV_WORKER_MEM_CAP_BY_MODE.values())
    file_path = dispatch_admission.admission_env_file(source, live=live)
    file_values: dict[str, str] = {}
    if file_path is not None:
        from lu_machinery.common import user_config

        try:
            text = file_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if not user_config.absent(file_path):
                raise ValueError("the deployment env file cannot be read (FileNotFoundError)") from None
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"the deployment env file cannot be read ({type(exc).__name__})") from None
        else:
            file_values = dispatch_admission.parse_admission_env(text, env_names)
    effective_env = {**file_values, **{k: source[k] for k in env_names if k in source}}

    raw_json = effective_env.get(ENV_WORKER_MEM_CAP_GIB)
    if raw_json is not None and raw_json.strip():
        try:
            parsed = json_depth.loads(
                raw_json,
                max_depth=4,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_no_duplicate_keys,
            )
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} is not a valid JSON object: {exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} must be a JSON object mapping dispatch mode to GiB")
        for key, value in parsed.items():
            if not isinstance(key, str) or key not in WORKER_MEM_CAP_MODES:
                raise ValueError(f"{ENV_WORKER_MEM_CAP_GIB} key {key!r} is not a valid dispatch mode")
            caps[key] = _validate_cap_gib(f"{ENV_WORKER_MEM_CAP_GIB}[{key!r}]", value)

    for mode, env_var in ENV_WORKER_MEM_CAP_BY_MODE.items():
        raw_mode = effective_env.get(env_var)
        if raw_mode is not None and raw_mode.strip():
            caps[mode] = _parse_cap_env_float(env_var, raw_mode.strip())

    return caps


def worker_memory_cap_bytes(mode: str, env: Mapping[str, str] | None = None) -> int:
    """Return the page-aligned deployment ceiling for dispatch ``mode``."""
    if mode not in WORKER_MEM_CAP_MODES:
        raise ValueError(f"unknown worker mode for memory cap: {mode!r}")
    gib = load_worker_memory_caps_gib(env)[mode]
    page = os.sysconf("SC_PAGESIZE")
    aligned = (round(gib * _GIB) // page) * page
    if aligned < page:
        raise ValueError(f"worker memory cap {gib!r} GiB for {mode!r} is below one memory page ({page} bytes)")
    return aligned


def worker_scope_memory_limits(
    mode: str,
    env: Mapping[str, str] | None = None,
) -> dispatch_isolation.ScopeMemoryLimits:
    """Keep high equal to max. Throttling anonymous memory without swap can stall the worker."""
    from lu_machinery.orchestration import dispatch_admission

    cap_bytes = worker_memory_cap_bytes(mode, env)
    if mode != "orchestrator":
        cap_bytes = min(cap_bytes, (4 if mode == "read-only" else 6) * _GIB)
    return dispatch_isolation.ScopeMemoryLimits(
        memory_max_bytes=cap_bytes,
        memory_high_bytes=cap_bytes,
        memory_swap_max_bytes=0,
        oom_policy="continue",
        tasks_max=dispatch_admission.limits_section(os.environ if env is None else env)["worker_tasks_max"],
    )


def spawn_supervisor(
    cmd: list[str], *, task_id: str, run_nonce: str, cwd: Path, stderr, stderr_log: Path, env: dict[str, str],
    scope_limits: tuple[int, int, float] | dispatch_isolation.ScopeLimits | None = None,
):
    """Start the supervisor in ``lu-dispatch.slice`` or, when isolation is unavailable, with plain ``Popen``.

    Uses ``dispatch_isolation.spawn_detached_worker``: the
    returned pid is the supervisor in both cases, and the launch fields (``launch_mode``,
    ``launch_unit``, ``launch_fallback_reason``, ``launch_user_bus``) go into the record. A refused
    fallback (a caller inside a driver scope or any mode on a managed host) or an ambiguous scoped start raises
    :class:`LaunchRefused` with the failure code; it is never relaunched. ``scope_limits``
    accepts either the legacy ``(RuntimeMaxSec, TimeoutStopSec, start_by)`` tuple for an orchestrator
    turn or :class:`dispatch_isolation.ScopeLimits` carrying runtime and/or per-worker memory limits.
    """
    managed = is_managed_host()
    bounded: dict[str, Any] = {}
    if isinstance(scope_limits, dispatch_isolation.ScopeLimits):
        if scope_limits.runtime_max_s is not None or scope_limits.stop_timeout_s is not None:
            bounded.update(
                allow_fallback=False,
                runtime_max_s=scope_limits.runtime_max_s,
                stop_timeout_s=scope_limits.stop_timeout_s,
                start_by=scope_limits.start_by,
            )
        if scope_limits.memory is not None:
            bounded["memory_limits"] = scope_limits.memory
        if scope_limits.allow_fallback is not None:
            bounded["allow_fallback"] = scope_limits.allow_fallback
    elif scope_limits is not None:
        bounded.update(
            allow_fallback=False,
            runtime_max_s=scope_limits[0],
            stop_timeout_s=scope_limits[1],
            start_by=scope_limits[2],
        )
    if managed:
        bounded["allow_fallback"] = False
    try:
        process, launch = dispatch_isolation.spawn_detached_worker(
            cmd,
            task_id=task_id,
            run_nonce=run_nonce,
            popen=functools.partial(subprocess.Popen, cwd=cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            stderr_log=stderr_log,
            **bounded,
        )
    except dispatch_isolation.DispatchIsolationError as exc:
        refused = str(exc).startswith("fallback-refused:")
        base_code = "dispatch_fallback_refused" if refused else "dispatch_isolation_failed"
        if (
            managed
            and isinstance(exc, dispatch_isolation.LaunchNotStarted)
            and not str(exc).startswith("orchestrator_lease_budget_short:")
        ):
            code = "worker_memory_cap_unverified"
        else:
            code = base_code
        message = f"dispatch isolation: {exc}"[:500]
        raise LaunchRefused(
            message,
            {"status": "failed", "error": f"{code}: {message}", "returncode_reason": base_code},
            never_started=isinstance(exc, dispatch_isolation.LaunchNotStarted),
        ) from None
    except (OSError, ValueError) as exc:
        # No supervisor process exists: fail like the legacy spawn instead of reporting a crash.
        message = f"Popen failed: {type(exc).__name__}: {exc}"[:500]
        raise LaunchRefused(message, {"status": "failed", "error": f"worker_spawn_failed: {message}"}) from None
    return process, launch.as_state()

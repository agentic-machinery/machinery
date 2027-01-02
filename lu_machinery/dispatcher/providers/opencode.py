"""Native OpenCode routes for DeepSeek V4.1 Flash, SubQ Savant, Gemini API and OpenAI API credits."""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.ai_agent_bridge.routing_guard import SAVANT_MODEL, SAVANT_PROVIDER, savant_request_store
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.dispatcher.providers import is_ukrainian_content_task, load_product_sources_server
from lu_machinery.dispatcher.providers.stream_json import SOURCES_SERVER
from lu_machinery.dispatcher.types import Invocation, ParsedResult, TaskSpec
from lu_machinery.lib.git_identity import git_identity_env
from lu_machinery.orchestration import dispatch_isolation

_LOG = logging.getLogger(__name__)

_SAVANT_API = "https://api.subq.ai/v1"
_SAVANT_KEY_FILE_ENV = "LU_SUBQ_API_KEY_FILE"
_SAVANT_MANAGER_ENV_MAX_BYTES = 1024 * 1024
_SAVANT_CONTEXT = 4_000_000
_SAVANT_DEFAULT_MAX_TOKENS = 64_000
# Revalidate the full request body before widening the compatible OpenCode version.
_SAVANT_OPENCODE_VERSION = "1.19.6"
# Public classes give Savant OpenCode's read-only file tools on the write boundary's snapshot of the published
# start commit; private classes keep every tool disabled and the prompt as the only input (designated approval,
# conditions C1-C4). The snapshot cap and the run's upstream byte ceiling bound what reaches SubQ. A public write
# run (#898) also gets the ``edit`` permission on its own copy of that view; the boundary turns its edits into a
# patch once it exits. OpenCode 1.19.6 offers this model its edit and write tools, which change and add files;
# none of its tools deletes or renames one (docs/runbooks/savant.md).
_SAVANT_TOOL_CLASSES = frozenset({"public-code", "public-docs"})
# OpenCode 1.19.6 has no ``list`` tool: ``read`` lists a directory under the ``read`` permission.
_SAVANT_READ_TOOLS = ("read", "grep", "glob")
SAVANT_SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024
SAVANT_UPLOAD_MAX_BYTES = 16 * 1024 * 1024
_PINNED_AGENTS = ("build", "title", "summary", "compaction")
# OpenCode merges a checkout's own config files and directory below the injected config.
_PROJECT_CONFIG = ("opencode.json", "opencode.jsonc", ".opencode")
_BUDGETS = Path(__file__).resolve().parents[2] / "config" / "agent_budgets.yaml"
_PROBE_TIMEOUT_S = 10.0
_CONFIG_TIMEOUT_S = 60.0

# Gemini API endpoints (owner order 2026-12-10): Gemini 4 Neon on the paid Gemini API key of one Google AI
# plan account, so its monthly Gemini API credits pay for the run. One endpoint per account, never pooled.
# OpenCode's built-in ``google`` provider (@ai-sdk/google) serves the model with tools; its reasoning
# variants are low, medium and high (the SDK has no xhigh). A write run is author work only; a read-only run may
# read, advise or review, and its key stays with the host relay (``gemini_api_relay``).
GEMINI_ENDPOINTS = {"gemini-a": "a", "gemini-b": "b"}
_GEMINI_PROVIDER = "google"
_GEMINI_AGENT = "build"
# The private binding names each account's key file and credit facts; never the key itself.
GEMINI_ACCOUNTS_FILE_ENV = "LU_GEMINI_API_ACCOUNTS_FILE"
_GEMINI_ACCOUNTS_FILE = "gemini_api_accounts.json"
_GEMINI_KEY_MAX_BYTES = 4096
# Estimated credit left below which a run is refused: one long run must not reach the paid balance.
GEMINI_DISPATCH_FLOOR_USD = Decimal("5")
# Environment names any Google client reads a key from; none reaches a Gemini run (its key is a file reference).
_GOOGLE_KEY_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")

# OpenAI API endpoints (owner order 2026-12-11, #2549): OpenAI models (gpt-6.2-sol first; gpt-6.3-astra
# once in the catalog) on one account's paid OpenAI API key, spending the monthly API credit benefit that
# Codex CLI refuses (codex_byok_restricted_by_api_credit_promo). One endpoint per account, never pooled.
# OpenCode's built-in ``openai`` provider (@ai-sdk/openai) serves the model with tools and reasoning
# variants (medium, high); an explicit model definition lets OpenCode 1.19.6 serve gpt-6.2-sol.
# Sol reviews and advises in read-only mode only. No driving.
OPENAI_ENDPOINTS = {"openai-a": "a", "openai-b": "b"}
OPENAI_CREDIT_POOLS = {"openai-a": "codex:a:api_credit", "openai-b": "codex:b:api_credit"}
_OPENAI_PROVIDER = "openai"
_OPENAI_ACCOUNTS_FILE_ENV = "LU_OPENAI_API_ACCOUNTS_FILE"
_OPENAI_ACCOUNTS_FILE = "openai_api_accounts.json"
_OPENAI_KEY_MAX_BYTES = 4096
OPENAI_DISPATCH_FLOOR_USD = Decimal("5")
# Environment names any OpenAI/Codex/OpenRouter client reads a key from; none reaches an OpenAI API run.
_OPENAI_KEY_NAMES = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENROUTER_API_KEY")


@dataclass(frozen=True)
class ApiKeyBinding:
    """One account's private binding: where its key is and how much credit it has claimed since when."""

    key_file: Path = field(repr=False)
    budget_usd: Decimal
    observed_at: datetime
    valid_until: date


GeminiApiBinding = ApiKeyBinding
OpenAiApiBinding = ApiKeyBinding


def is_gemini_endpoint(selected: str | None) -> bool:
    return selected in GEMINI_ENDPOINTS


def is_openai_endpoint(selected: str | None) -> bool:
    return selected in OPENAI_ENDPOINTS


def openai_account(selected: str | None) -> str | None:
    return OPENAI_ENDPOINTS.get(selected) if selected is not None else None


def openai_credit_pool(selected: str | None) -> str | None:
    return OPENAI_CREDIT_POOLS.get(selected) if selected is not None else None


def main_only_endpoint(provider: str | None) -> bool:
    """Whether ``--provider`` (or, when absent, the configured default) selects a host-bound API-key endpoint
    (Gemini or OpenAI), whose binding and key exist only on main. An endpoint that cannot be resolved is kept
    on main too; admission refuses it there."""
    try:
        selected = endpoint(provider)
        return is_gemini_endpoint(selected) or is_openai_endpoint(selected)
    except ValueError:
        return True


def _valid_file_ref_path(raw_path: str) -> bool:
    return (
        bool(raw_path)
        and Path(raw_path).is_absolute()
        and not any(ord(char) < 32 or ord(char) == 127 or char in '"\\{}' for char in raw_path)
    )


def _api_key_binding(
    account: str,
    *,
    env_var: str,
    filename: str,
    valid_accounts: Mapping[str, str],
    prefix: str,
    environ: Mapping[str, str] | None = None,
) -> ApiKeyBinding:
    from lu_machinery.agent_runtime.attempt_boundary import (
        ClaudeAccountRefused,
        _read_private_json,
        _user_config_file,
    )

    path = _user_config_file(environ, env_var, filename)
    try:
        # The reader's codes are registered under the Claude binding's name (as for codex_accounts.json).
        data = None if path is None else _read_private_json(path, limit=16384, code="claude_account_binding")
    except ClaudeAccountRefused as exc:
        raise ValueError(f"{prefix}_refused: {exc.code.replace('claude_account', prefix)}") from None
    if data is None:
        raise ValueError(f"{prefix}_refused: {prefix}_binding_missing")
    try:
        if (not isinstance(data, dict) or set(data) != {"schema_version", "accounts"}
                or type(data["schema_version"]) is not int or data["schema_version"] != 1
                or not isinstance(data["accounts"], dict)
                or not set(data["accounts"]) <= set(valid_accounts.values())):
            raise ValueError
        entry = data["accounts"].get(account)
        if entry is None:
            raise LookupError
        if not isinstance(entry, dict) or set(entry) != {"key_file", "budget_usd", "observed_at", "valid_until"}:
            raise ValueError
        key_file, budget = entry["key_file"], entry["budget_usd"]
        observed, valid = entry["observed_at"], entry["valid_until"]
        if (not isinstance(key_file, str) or not _valid_file_ref_path(key_file)
                or type(budget) not in (int, float) or not isinstance(observed, str) or not isinstance(valid, str)):
            raise ValueError
        amount = Decimal(str(budget))
        if not amount.is_finite() or not 0 < amount <= Decimal("1e9"):
            raise ValueError
        observed_at = datetime.fromisoformat(observed.replace("Z", "+00:00"))
        valid_until = date.fromisoformat(valid)
        if observed_at.tzinfo is None or valid_until < observed_at.astimezone(UTC).date():
            raise ValueError
        return ApiKeyBinding(Path(key_file), amount, observed_at.astimezone(UTC), valid_until)
    except LookupError:
        raise ValueError(f"{prefix}_refused: account {account} is not bound") from None
    except (TypeError, ValueError, InvalidOperation):
        raise ValueError(f"{prefix}_refused: {prefix}_binding_invalid") from None


def gemini_api_binding(account: str, environ: Mapping[str, str] | None = None) -> GeminiApiBinding:
    """The account's entry of the private ``gemini_api_accounts.json``; a value-free ValueError otherwise.

    Format: {"schema_version": 1, "accounts": {"a": {"key_file": "<absolute path>", "budget_usd": 100,
    "observed_at": "YYYY-MM-DDTHH:MM:SSZ", "valid_until": "YYYY-MM-DD"}, "b": {...}}}. ``budget_usd`` is the
    credit left as AI Studio's Billing page showed it at ``observed_at`` (an exact UTC instant; spend counts
    from it), and ``valid_until`` the last day before the earliest included monthly grant expires: after it
    the credit reads unknown until the binding is refreshed. The key file path is handed to OpenCode as a
    ``{file:...}`` config reference, so it may not hold a quote, backslash or brace.
    LU_GEMINI_API_ACCOUNTS_FILE overrides the location.
    """
    return _api_key_binding(
        account, env_var=GEMINI_ACCOUNTS_FILE_ENV, filename=_GEMINI_ACCOUNTS_FILE,
        valid_accounts=GEMINI_ENDPOINTS, prefix="gemini_api", environ=environ,
    )


def openai_api_binding(account: str, environ: Mapping[str, str] | None = None) -> OpenAiApiBinding:
    """The account's entry of the private ``openai_api_accounts.json``; a value-free ValueError otherwise.

    Format: {"schema_version": 1, "accounts": {"a": {"key_file": "<absolute path>", "budget_usd": 200,
    "observed_at": "YYYY-MM-DDTHH:MM:SSZ", "valid_until": "YYYY-MM-DD"}, "b": {...}}}. ``budget_usd`` is the
    credit left as OpenAI's billing page showed it at ``observed_at`` (an exact UTC instant; spend counts from
    it), and ``valid_until`` the last UTC day before the current monthly grant expires: after it the credit
    reads unknown until the binding is refreshed. The key file path is handed to OpenCode as a ``{file:...}``
    config reference, so it may not hold a quote, backslash or brace.
    LU_OPENAI_API_ACCOUNTS_FILE overrides the location.
    """
    return _api_key_binding(
        account, env_var=_OPENAI_ACCOUNTS_FILE_ENV, filename=_OPENAI_ACCOUNTS_FILE,
        valid_accounts=OPENAI_ENDPOINTS, prefix="openai_api", environ=environ,
    )


def _read_api_key(key_file: Path, *, max_bytes: int, prefix: str) -> str:
    """The key file's one raw key. Keep the path and value out of diagnostics and task records."""
    from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused, _read_private_bytes

    try:
        raw = _read_private_bytes(key_file, limit=max_bytes, code="claude_account_binding")
    except ClaudeAccountRefused as exc:
        raise ValueError(f"{prefix}_refused: {exc.code.replace('claude_account_binding', f'{prefix}_key')}") from None
    try:
        key = (raw or b"").removesuffix(b"\n").removesuffix(b"\r").decode("ascii")
    except UnicodeDecodeError:
        key = ""
    if not key or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError(f"{prefix}_refused: {prefix}_key_missing_or_malformed")
    return key


def read_gemini_api_key(key_file: Path) -> str:
    return _read_api_key(key_file, max_bytes=_GEMINI_KEY_MAX_BYTES, prefix="gemini_api")


def _openai_api_key(binding: OpenAiApiBinding) -> str:
    return _read_api_key(binding.key_file, max_bytes=_OPENAI_KEY_MAX_BYTES, prefix="openai_api")


def _key_outside_workspace(key_file: Path, *roots: Path | None, prefix: str) -> None:
    """Refuse a key file located inside the checkout or worktree, where in-workspace tools can read it."""
    resolved_key = Path(os.path.realpath(key_file))
    for root in roots:
        if root is None:
            continue
        resolved_root = Path(os.path.realpath(root))
        if resolved_key == resolved_root or resolved_key.is_relative_to(resolved_root):
            raise ValueError(f"{prefix}_refused: {prefix}_key_in_workspace")


def worktree_escaping_symlink(worktree: Path) -> Path | None:
    """Return the first symlink inside ``worktree`` that resolves outside it or loops, else ``None``.

    OpenCode 1.19.6 checks workspace containment lexically on Linux, so a symlink in a read-only
    checkout pointing outside the worktree would bypass ``external_directory: deny``. Failing closed
    on any escaping, cyclic or unreadable symlink closes that path before OpenCode starts.
    """
    root = Path(os.path.realpath(worktree))

    def _raise(exc: OSError) -> None:
        raise exc

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise):
        for name in (*dirnames, *filenames):
            entry = Path(dirpath) / name
            if not entry.is_symlink():
                continue
            try:
                target = Path(os.path.realpath(entry, strict=True))
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    return entry  # symlink loop (ELOOP), EACCES, etc.: fail closed
                target = Path(os.path.realpath(entry, strict=False))
            if target != root and not target.is_relative_to(root):
                return entry
    return None


def _refuse_worktree_escaping_symlinks(worktree: Path | None, *, prefix: str) -> None:
    if worktree is None or not worktree.is_dir():
        return
    try:
        escaped = worktree_escaping_symlink(worktree)
    except OSError:
        raise ValueError(f"{prefix}_refused: {prefix}_workspace_symlink_escape") from None
    if escaped is not None:
        raise ValueError(f"{prefix}_refused: {prefix}_workspace_symlink_escape")
def _resolved_key_file(binding: ApiKeyBinding, *, prefix: str) -> Path:
    """Canonical path to a validated key file, safe for OpenCode ``{file:...}`` and read-only binds."""
    resolved = Path(os.path.realpath(binding.key_file))
    if not _valid_file_ref_path(str(resolved)):
        raise ValueError(f"{prefix}_refused: {prefix}_binding_invalid")
    return resolved


def openai_api_key_file(provider: str | None, environ: Mapping[str, str] | None = None) -> Path:
    """Validated canonical key-file path for an OpenAI OpenCode endpoint (for read-only boundary binds)."""
    selected = endpoint(provider)
    if not is_openai_endpoint(selected):
        raise ValueError(f"openai_api_refused: {selected} is not an OpenAI API endpoint")
    binding = openai_api_binding(OPENAI_ENDPOINTS[selected], environ)
    _openai_api_key(binding)
    return _resolved_key_file(binding, prefix="openai_api")


def gemini_api_key_file(provider: str | None, environ: Mapping[str, str] | None = None) -> Path:
    """Validated canonical key-file path for a Gemini OpenCode endpoint, for the read-only run's host relay."""
    selected = endpoint(provider)
    if not is_gemini_endpoint(selected):
        raise ValueError(f"gemini_api_refused: {selected} is not a Gemini API endpoint")
    binding = gemini_api_binding(GEMINI_ENDPOINTS[selected], environ)
    read_gemini_api_key(binding.key_file)
    return _resolved_key_file(binding, prefix="gemini_api")


def gemini_api_accounts_file(environ: Mapping[str, str] | None = None) -> Path:
    """Canonical path of the private binding that names every account's key file; it need not be readable here."""
    from lu_machinery.agent_runtime.attempt_boundary import _user_config_file

    path = _user_config_file(environ, GEMINI_ACCOUNTS_FILE_ENV, _GEMINI_ACCOUNTS_FILE)
    if path is None:
        raise ValueError("gemini_api_refused: gemini_api_binding_missing")
    return Path(os.path.realpath(path))


def _dispatch_roles_for_spec(spec: TaskSpec) -> frozenset[str]:
    from lu_machinery.agent_runtime.model_pause import dispatch_roles
    from lu_machinery.review.language_lane import language_lane_enabled

    # Stored options carry an unused repeatable selector as "[]" (checks._REPEATABLE_SELECTORS)
    # and boolean flags may arrive as False/"False".
    typed: dict[str, Any] = {
        key: value for key, value in spec.options.items()
        if value not in ([], "[]", "", None, "None")
        and not (key == "require_review_verdict" and value in (False, "False"))
    }
    if "language_lane" in typed:
        typed["language_lane"] = language_lane_enabled(typed["language_lane"])
    return dispatch_roles({**typed, "mode": spec.mode})


def __getattr__(name: str) -> str:
    # Each host relay imports its one allowed identity when it binds its request path.
    if name == "GEMINI_MODEL_ID":
        from lu_machinery.review.model_catalog import routing_model

        return routing_model("seats", "google_api_credit")
    raise AttributeError(name)


def _api_model(selected: str, spec: TaskSpec | None) -> str:
    """Bind the account's exact API route to an active catalog capability before reading its key."""
    from lu_machinery.review.model_catalog import canonical_model_id, load_model_catalog

    catalog = load_model_catalog()
    gemini = is_gemini_endpoint(selected)
    provider = _GEMINI_PROVIDER if gemini else _OPENAI_PROVIDER
    wire = _opencode_models()[selected]
    model = wire.removeprefix(f"{provider}/")
    row = catalog["models"].get(model)
    if (wire != f"{provider}/{model}" or not row or row["family"] != provider or row["lifecycle"] != "active"
            or "opencode" not in row["transports"] or "opencode_api" not in row
            or (gemini and model != catalog["seats"]["google_api_credit"]["model_id"])
            or (not gemini and row.get("routing_wire_ids", {}).get("opencode") != wire)
            or (spec is not None and canonical_model_id(spec.model, catalog) != model)):
        prefix = "gemini" if gemini else "openai"
        raise ValueError(f"{prefix}_api_model_refused: {selected} requires its configured catalog model")
    return model


def _api_spec(model: str) -> dict[str, Any]:
    from lu_machinery.review.model_catalog import load_model_catalog

    return dict(load_model_catalog()["models"][model]["opencode_api"])


def _api_role_refusal(spec: TaskSpec, label: str) -> str | None:
    """A write run is author work only. Neither credit route takes driving."""
    roles = _dispatch_roles_for_spec(spec)
    provider = label.lower()
    if "driving" in roles:
        return f"{provider}_api_role_refused: the {label} API route takes no driving"
    if spec.mode not in ("read-only", "workspace-write"):
        return f"{provider}_api_mode_refused: the {label} API route supports read-only and workspace-write modes only"
    if roles & {"advice", "review"} and spec.mode != "read-only":
        return f"{provider}_api_role_refused: the {label} API route advises and reviews in read-only mode only"
    return None


def credit_floor_refusal(selected: str, reading: Mapping[str, Any], floor: Decimal, *, mode: str) -> str | None:
    """The reading already accounts for other live runs. Include the incoming run exactly once."""
    from lu_machinery.fleet.prepaid_status import load_model_prices

    remaining = reading.get("estimated_remaining_usd")
    if type(remaining) is not float or not math.isfinite(remaining):
        return f"opencode_endpoint_balance_unknown: {selected} estimated credit could not be read"
    if remaining < floor:
        return (f"opencode_endpoint_below_floor: {selected} estimated credit ${remaining:.2f} is below the "
                f"${floor:.2f} floor")
    try:
        reserve = load_model_prices().reserve_usd[mode]
    except (OSError, ValueError, KeyError):
        return f"opencode_endpoint_balance_unknown: {selected} reserve could not be read"
    if Decimal(str(remaining)) < floor + reserve:
        return (f"opencode_endpoint_below_floor: {selected} estimated credit ${remaining:.2f} cannot cover "
                f"the ${reserve:.2f} reserve and ${floor:.2f} floor")
    return None


def gemini_credit_refusal(
    selected: str, environ: Mapping[str, str] | None = None, *, mode: str, launching_task_id: str | None = None,
) -> str | None:
    """Refuse unless the account's estimated credit left is known and at least the floor.

    The key alone proves nothing: once the credits are used up the same key bills the paid balance.
    ``launching_task_id`` names the run being built: its own pre-launch record has spent nothing yet.
    """
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.fleet.prepaid_status import gemini_api_credit_estimate

    account = GEMINI_ENDPOINTS[selected]
    try:
        reading = gemini_api_credit_estimate(tasks_dir(), now=datetime.now(UTC), account=account, environ=environ,
                                             launching_task_id=launching_task_id)
    except Exception:  # any failure leaves the balance unknown, which refuses
        reading = {}
    return credit_floor_refusal(selected, reading, GEMINI_DISPATCH_FLOOR_USD, mode=mode)


def openai_credit_refusal(
    selected: str, environ: Mapping[str, str] | None = None, *, mode: str, launching_task_id: str | None = None,
) -> str | None:
    """Refuse unless the OpenAI account's estimated credit left is known and at least the floor."""
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.fleet.prepaid_status import openai_api_credit_estimate

    account = OPENAI_ENDPOINTS[selected]
    try:
        reading = openai_api_credit_estimate(tasks_dir(), now=datetime.now(UTC), account=account, environ=environ,
                                             launching_task_id=launching_task_id)
    except Exception:  # any failure leaves the balance unknown, which refuses
        reading = {}
    return credit_floor_refusal(selected, reading, OPENAI_DISPATCH_FLOOR_USD, mode=mode)


class OpenCodeEffortRefused(ValueError):
    """The selected route cannot honor an explicit effort."""


def _opencode_models() -> dict[str, str]:
    from lu_machinery.config_layer.agent_defaults import opencode_settings

    return {str(k): str(v) for k, v in opencode_settings()["models"].items()}


def _openrouter_config_dict() -> dict[str, Any]:
    """Pin the same route, agents and US-only provider list for the probe and launch."""
    from lu_machinery.config_layer.agent_defaults import opencode_settings

    cfg = opencode_settings()
    or_model = str(cfg["models"]["openrouter"])
    or_model_id = or_model.removeprefix("openrouter/")
    or_variant = str(cfg["openrouter_variant"])
    routing = {
        "only": [str(p) for p in cfg["openrouter_providers"]],
        "allow_fallbacks": False,
        "data_collection": "deny",
    }
    or_provider = {
        "whitelist": [or_model_id],
        "models": {
            or_model_id: {
                "id": or_model_id,
                "options": {"provider": routing},
                "variants": {or_variant: {"provider": routing}},
            }
        },
    }
    return {
        "enabled_providers": ["openrouter"],
        "small_model": or_model,
        "agent": {name: {"model": or_model} for name in _PINNED_AGENTS},
        "provider": {"openrouter": or_provider},
    }


def endpoint(provider: str | None) -> str:
    """The endpoint a ``--provider`` value selects; an unknown one is refused, never mapped."""
    from lu_machinery.config_layer.agent_defaults import opencode_settings

    cfg = opencode_settings()
    models = cfg["models"]
    selected = provider or str(cfg["default_endpoint"])
    if selected not in models:
        raise ValueError(f"opencode_endpoint_unknown: --provider {provider!r}; use one of {', '.join(models)}")
    return selected


def _endpoint_variant(selected: str, effort: str | None, *, model: str | None) -> str:
    from lu_machinery.config_layer.agent_defaults import opencode_settings

    # Direct variants come from OpenCode's deepseek-flash model metadata. Only the pinned
    # OpenRouter variant carries the provider allow-list when OpenCode applies variant options.
    if model is not None:
        model_spec = _api_spec(model)
        allowed_variants: tuple[str, ...] = tuple(model_spec["variants"])
        default_variant = str(model_spec["default_variant"])
    elif selected == "deepseek":
        from lu_machinery.config_layer.agent_defaults import agent_default_effort

        allowed_variants = ("low", "high", "max")
        default_variant = agent_default_effort("deepseek")
    else:
        default_variant = str(opencode_settings()["openrouter_variant"])
        allowed_variants = (default_variant,)
    variant = default_variant if effort is None else effort
    if variant not in allowed_variants:
        raise OpenCodeEffortRefused(
            f"opencode_effort_refused: {selected} does not offer effort {variant!r}; allowed: {', '.join(allowed_variants)}"
        )
    return variant


def savant_token_cap(raw: str | None) -> int:
    if raw is None:
        return _SAVANT_DEFAULT_MAX_TOKENS
    if raw.isascii() and raw.isdecimal() and len(raw) <= len(str(_SAVANT_CONTEXT)):
        cap = int(raw)
        if 0 < cap < _SAVANT_CONTEXT:
            return cap
    raise ValueError("savant_token_cap_refused: --max-tokens must be an integer from 1 to 3999999")


def _savant_host_key_path() -> str:
    """Read the configured path from the local user manager, even from a sanitized worker."""
    name = f"{_SAVANT_KEY_FILE_ENV}="
    paths: list[str] = []
    try:
        result = subprocess.run(
            [
                "busctl", "--user", "--json=short", "--auto-start=no", "get-property",
                "org.freedesktop.systemd1", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "Environment",
            ],
            env=dispatch_isolation.user_manager_env({"PATH": os.defpath}),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=dispatch_isolation.PROBE_TIMEOUT_S, check=False,
        )
        if result.returncode or len(result.stdout) > _SAVANT_MANAGER_ENV_MAX_BYTES:
            raise ValueError
        payload = json_depth.loads(result.stdout, max_depth=2)
        entries = payload.get("data") if isinstance(payload, dict) and payload.get("type") == "as" else None
        if not isinstance(entries, list):
            raise ValueError
        for entry in entries:
            if not isinstance(entry, str):
                raise ValueError
            if entry.startswith(name):
                paths.append(entry.removeprefix(name))
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        raise ValueError("savant_key_unavailable: could not read the systemd user manager environment") from None
    if len(paths) != 1:
        raise ValueError(f"savant_key_unavailable: expected one {_SAVANT_KEY_FILE_ENV} in the systemd user manager")
    return paths[0]


def _savant_api_key() -> str:
    """Read the operator's file. Keep the path and value out of diagnostics and task records."""
    override = os.environ.get(_SAVANT_KEY_FILE_ENV)
    path = Path(_savant_host_key_path() if override is None else override)
    if not path.is_absolute():
        raise ValueError(f"savant_key_unavailable: configure {_SAVANT_KEY_FILE_ENV} with an absolute path")
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fd = safe_open_below(directory, path.name, os.O_RDONLY)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            if stat.S_IMODE(os.fstat(stream.fileno()).st_mode) != 0o600:
                raise ValueError
            raw = stream.read(4097)
        key = raw.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")
        if len(raw) > 4096 or not key or any(not 33 <= ord(char) <= 126 for char in key):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("savant_key_unavailable: expected an owned mode-600 file with one raw key") from None
    return key


def savant_tools(data_class: str | None) -> bool:
    """Whether a Savant run of this admitted class gets the read-only file tools."""
    return data_class in _SAVANT_TOOL_CLASSES


def savant_read_paths(options: dict[str, str]) -> list[str]:
    """The ``--read-path`` values the task record carries, in order (none: the whole tree)."""
    raw = options.get("read_paths")
    paths = json_depth.loads(raw, max_depth=2) if raw else []
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError("savant_read_path_refused: the task record's read paths are malformed")
    return paths


def _savant_runtime_refusal(env: dict[str, str]) -> str | None:
    # OpenCode merges managed Linux config after OPENCODE_CONFIG_CONTENT. It can
    # change the destination, request options, permissions, or system prompt.
    try:
        Path("/etc/opencode").lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return "savant_runtime_refused: cannot verify that managed OpenCode configuration is absent"
    else:
        return "savant_runtime_refused: managed OpenCode configuration is present"
    try:
        result = subprocess.run(
            ["opencode", "--version"], env={"PATH": env.get("PATH", os.defpath)},
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT_S, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return "savant_runtime_refused: OpenCode version probe failed"
    if result.returncode or result.stdout.strip() != _SAVANT_OPENCODE_VERSION:
        return f"savant_runtime_refused: OpenCode {_SAVANT_OPENCODE_VERSION} is required by the verified SubQ route"
    return None


def _savant_build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    from lu_machinery.dispatcher.checks import check_model_admission

    prompt = spec.prompt_file.read_bytes()
    check_model_admission(
        spec.agent, spec.model, spec.mode, {**spec.options, "provider": spec.provider, "effort": spec.effort}, prompt,
    )
    store = savant_request_store(spec.options.get("data_class"))
    effort = spec.effort
    if effort is None:
        raise ValueError("savant_effort_refused: the route requires a recorded effort")
    cap = savant_token_cap(spec.options.get("max_tokens"))
    if refusal := _savant_runtime_refusal(env):
        raise ValueError(refusal)
    key = _savant_api_key()
    if key.encode("ascii") in prompt:
        raise ValueError("savant_prompt_refused: prompt contains the configured SubQ credential")
    route = f"{SAVANT_PROVIDER}/{SAVANT_MODEL}"
    tools = savant_tools(spec.options.get("data_class"))
    if not tools and savant_read_paths(spec.options):
        raise ValueError("savant_read_path_refused: --read-path needs a public data class; private runs read no files")
    write = spec.mode == "workspace-write"
    if write and not tools:
        raise ValueError("savant_write_refused: a write run needs --data-class public-code or public-docs")
    config = {
        "model": route,
        "small_model": route,
        "enabled_providers": [SAVANT_PROVIDER],
        "autoupdate": False,
        "share": "disabled",
        # No formatter rewrites an edit and no language server starts or downloads: the draft is the model's edits.
        "formatter": False,
        "lsp": False,
        "permission": {"*": "deny", **({"external_directory": "deny", **dict.fromkeys(_SAVANT_READ_TOOLS, "allow"),
                                        **({"edit": "allow"} if write else {})} if tools else {})},
        "provider": {SAVANT_PROVIDER: {
            "name": "SubQ",
            "npm": "@ai-sdk/openai-compatible",
            "env": ["SUBQ_API_KEY"],
            "options": {"baseURL": _SAVANT_API},
            "models": {SAVANT_MODEL: {
                "name": "SubQ Savant 1.4",
                "reasoning": True,
                "limit": {"context": _SAVANT_CONTEXT, "output": cap},
                "options": {"reasoningEffort": effort, **({} if store else {"store": False})},
            }},
        }},
    }
    child_env = {name: value for name, value in env.items() if name != "DEEPSEEK_API_KEY"}
    child_env.update(
        SUBQ_API_KEY=key,
        OPENCODE_CONFIG_CONTENT=json.dumps(config, separators=(",", ":")),
        OPENCODE_DISABLE_PROJECT_CONFIG="1",
        OPENCODE_DISABLE_CLAUDE_CODE="1",
        OPENCODE_DISABLE_DEFAULT_PLUGINS="1",
        OPENCODE_DISABLE_MODELS_FETCH="1",
        OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX=str(cap),
        # /tmp is private to the read-only boundary. Isolate CLI auth, history and config from the host.
        XDG_CACHE_HOME="/tmp/savant/cache",
        XDG_CONFIG_HOME="/tmp/savant/config",
        XDG_DATA_HOME="/tmp/savant/data",
        XDG_STATE_HOME="/tmp/savant/state",
    )
    directory = "/tmp"  # private to the read-only boundary and empty
    if tools:
        from lu_machinery.dispatcher.write_boundary import SNAPSHOT_INSIDE

        directory = SNAPSHOT_INSIDE
    argv = ["opencode", "run", "--pure", "--dir", directory, "--title", "Savant trial", "--model", route,
            "--format", "json"]
    return Invocation(argv, prompt, child_env, None)


def _remaining_usd(selected: str, key: str) -> float | None:
    """Read sanitized prepaid USD; the legacy key argument is unused."""
    from lu_machinery.api.subscription_usage import _private_usage

    module = _private_usage()
    return None if module is None else module.prepaid_remaining_usd(selected, timeout_s=_PROBE_TIMEOUT_S)


def _config_conflict(
    resolved: object, provider: str, block: object, route: str,
) -> str | None:
    """Why OpenCode's resolved config could reach another model, provider route or credential, or None.

    ``block`` is the exact provider block the launch sets; an inherited provider
    option, such as another API key, base URL or header, makes the resolved block differ.
    """
    if not isinstance(resolved, dict):
        return "the resolved config could not be read"
    if resolved.get("enabled_providers") != [provider]:
        return "enabled_providers is overridden"
    if resolved.get("plugin"):
        return "a plugin is configured"
    if resolved.get("small_model") != route:
        return "small_model is overridden"
    if (resolved.get("provider") or {}).get(provider) != block:
        return f"the {provider} provider block is overridden"
    for kind in ("agent", "mode"):
        entries = resolved.get(kind) or {}
        if not isinstance(entries, dict):
            return f"{kind} could not be read"
        for name, entry in entries.items():
            # Agent options are merged over the model's routing options on every call.
            if not isinstance(entry, dict) or entry.get("options"):
                return f"{kind} {name!r} sets request options"
            if name in _PINNED_AGENTS and entry.get("model", route) != route:
                return f"{kind} {name!r} sets another model"
    return None


def _resolved_config(env: dict[str, str], content: str) -> object:
    """OpenCode's resolved config under a launch environment, or None. Never logged."""
    try:
        done = subprocess.run(
            ["opencode", "debug", "config"], env={**env, "OPENCODE_CONFIG_CONTENT": content},
            cwd=env.get("HOME") or Path.home(), capture_output=True, text=True, timeout=_CONFIG_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return json_depth.loads(done.stdout, max_depth=512) if done.returncode == 0 else None
    except ValueError:
        return None


def _project_config(worktree: Path, repo: Path | None, sha: str | None) -> list[str] | None:
    """The checkout's OpenCode config paths (existing directory or start commit), or None when unreadable."""
    found = [name for name in _PROJECT_CONFIG if (worktree / name).exists()]
    if repo is not None and sha:
        try:
            done = subprocess.run(
                ["git", "-C", str(repo), "ls-tree", "--name-only", sha, "--", *_PROJECT_CONFIG],
                capture_output=True, text=True, timeout=_CONFIG_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode:
            return None
        found += done.stdout.split()
    return sorted(set(found))


def endpoint_refusal(
    provider: str | None,
    env: dict[str, str] | None = None,
    *,
    effort: str | None = None,
    worktree: Path | None = None,
    repo: Path | None = None,
    sha: str | None = None,
    spec: TaskSpec | None = None,
) -> str | None:
    """The typed refusal for the selected endpoint before spawn, or None when it may run.

    An unsupported variant is refused before probing the endpoint.
    An endpoint with no configured access, an unreadable balance or a balance below its
    ``dispatch_floor_usd`` is refused; the other endpoint is never tried instead. The OpenRouter,
    Gemini API and OpenAI API endpoints are also refused when the checkout carries OpenCode config
    or the resolved config could still route a call off the pinned model or provider block.
    """
    selected = endpoint(provider)
    if selected == SAVANT_PROVIDER:
        if refusal := _savant_runtime_refusal(env or {}):
            return refusal
        try:
            key = _savant_api_key()
        except ValueError as exc:
            return str(exc)
        if spec is not None and key.encode("ascii") in spec.prompt_file.read_bytes():
            return "savant_prompt_refused: prompt contains the configured SubQ credential"
        return None
    try:
        model_id = _api_model(selected, spec) if is_openai_endpoint(selected) or is_gemini_endpoint(selected) else None
        _endpoint_variant(selected, effort, model=model_id)
    except ValueError as exc:
        return str(exc)
    if model_id is not None and is_openai_endpoint(selected):
        if spec is not None and (refusal := _api_role_refusal(spec, "OpenAI")):
            return refusal
        try:
            binding = openai_api_binding(OPENAI_ENDPOINTS[selected])
            key = _openai_api_key(binding)
            key_file = _resolved_key_file(binding, prefix="openai_api")
            _key_outside_workspace(
                key_file, worktree, repo, spec.worktree if spec is not None else None, prefix="openai_api",
            )
            if spec is not None and spec.mode == "read-only":
                _refuse_worktree_escaping_symlinks(worktree or spec.worktree, prefix="openai_api")
        except ValueError as exc:
            return f"opencode_endpoint_no_access: {selected}: {exc}"
        if spec is not None and key.encode("ascii") in spec.prompt_file.read_bytes():
            return "openai_api_prompt_refused: prompt contains the configured OpenAI API credential"
        if worktree is not None:
            project = _project_config(worktree, repo, sha)
            if project is None:
                return f"opencode_endpoint_config_conflict: {selected}: the checkout's OpenCode config could not be read"
            if project:
                return f"opencode_endpoint_config_conflict: {selected}: the checkout carries OpenCode config {', '.join(project)}"
        route = f"{_OPENAI_PROVIDER}/{model_id}"
        resolved = _resolved_config(env or {}, json.dumps(_openai_config_dict(route), separators=(",", ":")))
        if conflict := _config_conflict(resolved, _OPENAI_PROVIDER, _openai_provider_block(model_id), route):
            return f"opencode_endpoint_config_conflict: {selected}: {conflict}"
        return openai_credit_refusal(selected, mode=spec.mode if spec is not None else "workspace-write")
    if model_id is not None and is_gemini_endpoint(selected):
        if spec is not None and (refusal := _api_role_refusal(spec, "Gemini")):
            return refusal
        try:
            binding = gemini_api_binding(GEMINI_ENDPOINTS[selected])
            key = read_gemini_api_key(binding.key_file)
            if spec is not None and spec.mode == "read-only":
                _key_outside_workspace(_resolved_key_file(binding, prefix="gemini_api"), worktree, repo, spec.worktree,
                                       prefix="gemini_api")
        except ValueError as exc:
            return f"opencode_endpoint_no_access: {selected}: {exc}"
        if spec is not None and key.encode("ascii") in spec.prompt_file.read_bytes():
            return "gemini_api_prompt_refused: prompt contains the configured Gemini API credential"
        if worktree is not None:
            project = _project_config(worktree, repo, sha)
            if project is None:
                return f"opencode_endpoint_config_conflict: {selected}: the checkout's OpenCode config could not be read"
            if project:
                return f"opencode_endpoint_config_conflict: {selected}: the checkout carries OpenCode config {', '.join(project)}"
        # Resolved without the key reference: any inherited google provider option (a key, base URL or header)
        # would bill or reach another account than the selected one.
        route = f"{_GEMINI_PROVIDER}/{model_id}"
        resolved = _resolved_config(env or {}, json.dumps(_gemini_config_dict(route), separators=(",", ":")))
        if conflict := _config_conflict(resolved, _GEMINI_PROVIDER, _gemini_provider_block(route), route):
            return f"opencode_endpoint_config_conflict: {selected}: {conflict}"
        return gemini_credit_refusal(selected, mode=spec.mode if spec is not None else "workspace-write")

    from lu_machinery.api import subscription_usage as usage
    from lu_machinery.config_layer.loader import read_runtime_yaml

    module = usage._private_usage()
    if module is None:
        return f"opencode_endpoint_balance_unknown: {selected} balance could not be read"
    if not module.api_key_present(selected):
        return f"opencode_endpoint_no_access: {selected} has no configured API key"
    if selected == "openrouter":
        project = _project_config(worktree, repo, sha) if worktree is not None else []
        if project is None:
            return "opencode_endpoint_config_conflict: openrouter: the checkout's OpenCode config could not be read"
        if project:
            return f"opencode_endpoint_config_conflict: openrouter: the checkout carries OpenCode config {', '.join(project)}"
        config = _openrouter_config_dict()
        resolved = _resolved_config(env or {}, json.dumps(config, separators=(",", ":")))
        if conflict := _config_conflict(resolved, selected, config["provider"][selected], config["small_model"]):
            return f"opencode_endpoint_config_conflict: openrouter: {conflict}"
    floor = float(read_runtime_yaml(_BUDGETS)[selected]["dispatch_floor_usd"])
    remaining = _remaining_usd(selected, "")
    if not isinstance(remaining, (int, float)) or isinstance(remaining, bool) or not math.isfinite(remaining):
        return f"opencode_endpoint_balance_unknown: {selected} balance could not be read"
    if remaining < floor:
        return f"opencode_endpoint_below_floor: {selected} balance ${remaining:.2f} is below the ${floor:.2f} floor"
    return None


def _agent_rules(env: dict[str, str], cwd: Path) -> object:
    """OpenCode's effective permission rules for the pinned agent under a launch environment, or None.

    None also when ``opencode run --agent`` would not run that agent: OpenCode 1.19.6 falls back to the default
    agent, whose rules were never read, when the named one is missing or configured as a subagent; and a
    configured ``name`` renames it, so the model turn resolves the agent by that other name.
    """
    run_cwd = cwd if cwd.is_dir() else Path(env.get("HOME") or Path.home())
    try:
        done = subprocess.run(
            ["opencode", "debug", "agent", _GEMINI_AGENT], env=env, cwd=run_cwd, capture_output=True, text=True,
            timeout=_CONFIG_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        agent = json_depth.loads(done.stdout, max_depth=512) if done.returncode == 0 else None
    except ValueError:
        return None
    if not isinstance(agent, dict) or agent.get("name") != _GEMINI_AGENT or agent.get("mode") not in ("primary", "all"):
        return None
    return agent.get("permission")


def _opencode_wildcard(value: str, pattern: str) -> bool:
    """OpenCode 1.19.6's ``Wildcard.match``: ``*`` and ``?`` are wildcards, every other character is literal
    (no ``[...]`` classes), and a trailing `` *`` also matches nothing, so ``task *`` matches ``task``."""
    value, pattern = value.replace("\\", "/"), pattern.replace("\\", "/")
    escaped = re.sub(r"[.+^${}()|[\]\\]", lambda found: "\\" + found.group(0), pattern)
    escaped = escaped.replace("*", ".*").replace("?", ".")
    if escaped.endswith(" .*"):
        escaped = escaped[:-3] + "( .*)?"
    return re.fullmatch(escaped, value, re.DOTALL) is not None


def _last_matching_rule(rules: list[object], permission_name: str, target: str | None = None) -> dict[str, Any] | None:
    """The last effective OpenCode permission rule matching ``permission_name`` (and ``target`` if given)."""
    last: dict[str, Any] | None = None
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        perm = rule.get("permission")
        pattern = rule.get("pattern")
        if not isinstance(perm, str) or not _opencode_wildcard(permission_name, perm):
            continue
        if target is not None and (not isinstance(pattern, str) or not _opencode_wildcard(target, pattern)):
            continue
        last = rule
    return last


def _subagent_refusal(
    env: dict[str, str],
    cwd: Path,
    *,
    prefix: str = "gemini_api",
    read_only_key_file: Path | None = None,
) -> str | None:
    """Refuse unless effective permissions deny subagents (and, for read-only OpenAI runs, bash and external reads).

    OpenCode appends agent-level rules (an operator's included) after the launch's own, and the last rule
    matching a permission decides, by OpenCode's own wildcard match. So the last rule matching ``task`` must
    deny every subagent, as OpenCode's own tool-disabling check reads it. For a read-only OpenAI API run,
    the last rule matching ``bash`` must also deny ``*``, and the last rule matching ``external_directory``
    against the mounted key file and its parent directory must deny access (OpenCode's own trailing allow rule
    for ``tool-output/*`` does not match a key outside that directory).
    """
    rules = _agent_rules(env, cwd)
    if not isinstance(rules, list):
        return f"{prefix}_config_refused: OpenCode's pinned agent or its effective permissions could not be confirmed"
    last_task = _last_matching_rule(rules, "task")
    if not isinstance(last_task, dict) or last_task.get("action") != "deny" or last_task.get("pattern") != "*":
        return f"{prefix}_config_refused: an inherited OpenCode permission can start subagents, whose usage is not metered"
    if read_only_key_file is not None:
        for denied_tool in ("bash", "edit"):
            last_tool = _last_matching_rule(rules, denied_tool)
            if not isinstance(last_tool, dict) or last_tool.get("action") != "deny" or last_tool.get("pattern") != "*":
                return f"{prefix}_config_refused: read-only API-key runs must deny {denied_tool} tool access"
        # OpenCode 1.19.6 external-directory.ts evaluates Permission.ask on path.join(dir, "*") globs,
        # so probe every ancestor glob from key_file.parent up to "/" plus the literal paths.
        ancestors = (read_only_key_file.parent, *read_only_key_file.parent.parents)
        ext_probes = (
            str(read_only_key_file),
            str(read_only_key_file.parent),
            *("/*" if str(anc) == "/" else f"{anc}/*" for anc in ancestors),
        )
        for probe_pattern in ext_probes:
            last_ext = _last_matching_rule(rules, "external_directory", probe_pattern)
            if not isinstance(last_ext, dict) or last_ext.get("action") != "deny":
                return f"{prefix}_config_refused: read-only API-key runs must deny external_directory access to the key path"
        # Also refuse any non-deny rule matching external_directory after our global deny *,
        # except OpenCode's single built-in trailing allow for */opencode/tool-output/*.
        last_global_deny = -1
        for idx, rule in enumerate(rules):
            if (
                isinstance(rule, dict)
                and isinstance(rule.get("permission"), str)
                and _opencode_wildcard("external_directory", rule["permission"])
                and rule.get("action") == "deny"
                and rule.get("pattern") == "*"
            ):
                last_global_deny = idx
        if last_global_deny < 0:
            return f"{prefix}_config_refused: read-only API-key runs must set external_directory deny *"
        for rule in rules[last_global_deny + 1 :]:
            if not isinstance(rule, dict):
                continue
            perm = rule.get("permission")
            if not isinstance(perm, str) or not _opencode_wildcard("external_directory", perm):
                continue
            if rule.get("action") == "deny":
                continue
            pat = rule.get("pattern")
            if not (isinstance(pat, str) and pat.replace("\\", "/").endswith("/opencode/tool-output/*")):
                return f"{prefix}_config_refused: read-only API-key runs must not allow unexpected external_directory rules"
    return None


def _gemini_subagent_refusal(env: dict[str, str], cwd: Path) -> str | None:
    return _subagent_refusal(env, cwd, prefix="gemini_api")


def _gemini_access(binding: GeminiApiBinding, mode: str, model_id: str) -> dict[str, object]:
    """The provider block's launch part: how this run's OpenCode reaches the model."""
    if mode == "read-only":
        from lu_machinery.dispatcher.gemini_api_relay import BASE_URL, PLACEHOLDER_KEY

        # The view has no cached model list, and the one built into OpenCode 1.19.6 does not know Neon. Reasoning
        # makes OpenCode derive the same low, medium and high thinking variants as its published metadata.
        return {"models": {model_id: _api_definition(model_id)},
                "options": {"apiKey": PLACEHOLDER_KEY, "baseURL": BASE_URL}}
    # OpenCode substitutes the file's content itself, so the key is in no environment a tool inherits.
    return {"options": {"apiKey": f"{{file:{binding.key_file}}}"}}


def _gemini_provider_block(route: str, access: Mapping[str, object] | None = None) -> dict[str, object]:
    return {"whitelist": [route.removeprefix(f"{_GEMINI_PROVIDER}/")], **(access or {})}


def _gemini_config_dict(route: str, access: Mapping[str, object] | None = None) -> dict[str, object]:
    """Pin every agent, the title call included, to the one model on the one provider the key pays for."""
    return {
        "enabled_providers": [_GEMINI_PROVIDER],
        "model": route,
        "small_model": route,
        "agent": {name: {"model": route} for name in _PINNED_AGENTS},
        "provider": {_GEMINI_PROVIDER: _gemini_provider_block(route, access)},
    }


def _api_definition(model_id: str) -> dict[str, object]:
    spec = _api_spec(model_id)
    return {"id": model_id, "name": spec["name"], "reasoning": True, "tool_call": True, "limit": dict(spec["limit"])}


def _openai_provider_block(model_id: str, key_file: Path | None = None) -> dict[str, object]:
    block: dict[str, object] = {
        "whitelist": [model_id],
        "models": {model_id: _api_definition(model_id)},
    }
    if key_file is not None:
        # OpenCode substitutes the file's content itself, so the key is in no environment a tool inherits.
        block["options"] = {"apiKey": f"{{file:{key_file}}}"}
    return block


def _openai_config_dict(route: str, key_file: Path | None = None) -> dict[str, object]:
    """Pin every agent, the title call included, to the one OpenAI model on the one provider the key pays for."""
    model_id = route.removeprefix(f"{_OPENAI_PROVIDER}/")
    return {
        "enabled_providers": [_OPENAI_PROVIDER],
        "model": route,
        "small_model": route,
        "agent": {name: {"model": route} for name in _PINNED_AGENTS},
        "provider": {_OPENAI_PROVIDER: _openai_provider_block(model_id, key_file)},
    }


def _workspace_sources_entry(spec: TaskSpec) -> dict[str, object] | None:
    """OpenCode ``mcp.sources`` definition from ``product_root()/.mcp.json``, or None when absent."""
    server = load_product_sources_server("opencode")
    if server is None:
        if is_ukrainian_content_task(spec.options):
            raise ValueError(
                f"opencode_sources_mcp_unavailable: product .mcp.json declares no active {SOURCES_SERVER!r} "
                "MCP server for this Ukrainian-content write task"
            )
        _LOG.warning(
            "opencode_sources_mcp_unavailable: product .mcp.json declares no active %r MCP server; "
            "continuing with writer-tool denies only",
            SOURCES_SERVER,
        )
        return None
    if server.url is not None:
        entry: dict[str, object] = {"type": "remote", "url": server.url, "enabled": True}
        if server.headers:
            entry["headers"] = dict(server.headers)
        return entry
    assert server.command is not None
    entry = {"type": "local", "command": [server.command, *server.args], "enabled": True}
    if server.env:
        entry["environment"] = dict(server.env)
    if server.cwd is not None:
        entry["cwd"] = server.cwd
    return entry


def _sources_permission(readers: tuple[str, ...], writers: tuple[str, ...]) -> dict[str, str]:
    """Allow only Sources readers. OpenCode uses the last matching rule."""
    permission: dict[str, str] = {f"{SOURCES_SERVER}_*": "deny"}
    for name in readers:
        permission[f"{SOURCES_SERVER}_{name}"] = "allow"
    for name in writers:
        permission[f"{SOURCES_SERVER}_{name}"] = "deny"
    return permission


def build(spec: TaskSpec, env: dict[str, str]) -> Invocation:
    selected = endpoint(spec.provider)
    if selected == SAVANT_PROVIDER:
        return _savant_build(spec, env)
    openai_route = is_openai_endpoint(selected)
    model_id = _api_model(selected, spec) if openai_route or is_gemini_endpoint(selected) else None
    if openai_route and (refusal := _api_role_refusal(spec, "OpenAI")
                         or openai_credit_refusal(selected, mode=spec.mode, launching_task_id=spec.task_id)):
        raise ValueError(refusal)
    variant = _endpoint_variant(selected, spec.effort, model=model_id)
    config = _openrouter_config_dict() if selected == "openrouter" else {}
    if model_id is not None:
        wire_route = f"{_OPENAI_PROVIDER if openai_route else _GEMINI_PROVIDER}/{model_id}"
    elif selected == "openrouter":
        wire_route = config["small_model"]
    else:
        wire_route = _opencode_models()[selected]
    argv = ["opencode", "run", "--model", wire_route, "--format", "json", "--variant", variant]
    child_env = env.copy()
    probe_config: dict[str, object] | None = None
    if model_id is not None and is_gemini_endpoint(selected):
        if refusal := _api_role_refusal(spec, "Gemini") or gemini_credit_refusal(
            selected, mode=spec.mode, launching_task_id=spec.task_id,
        ):
            raise ValueError(refusal)
        binding = gemini_api_binding(GEMINI_ENDPOINTS[selected])
        key = read_gemini_api_key(binding.key_file)
        if key.encode("ascii") in spec.prompt_file.read_bytes():
            raise ValueError("gemini_api_prompt_refused: prompt contains the configured Gemini API credential")
        # A write run's OpenCode reads only the selected account's key, as a file reference in its config; no key is
        # in the environment, which its shell tool and every command it runs inherit. A read-only run's config names
        # the write boundary's host relay instead, which adds the key outside the sandbox.
        config = _gemini_config_dict(wire_route, _gemini_access(binding, spec.mode, model_id))
        child_env = {name: value for name, value in env.items()
                     if name != "DEEPSEEK_API_KEY" and name not in _GOOGLE_KEY_NAMES}
        # No saved OpenCode login applies: an empty auth map replaces auth.json, so a saved Google key cannot
        # bill another account than the selected one (OpenCode 1.19.6 reads OPENCODE_AUTH_CONTENT first).
        child_env["OPENCODE_AUTH_CONTENT"] = "{}"
        # A fixed title skips the first-turn title request, whose usage never reaches the step events. The
        # build agent is pinned, so its effective permissions are the ones checked below. INFO logs on stderr
        # prove every stream attempt and error cause so failed runs can be bounded without silent drops.
        argv += ["--title", "Gemini API run", "--agent", _GEMINI_AGENT, "--print-logs", "--log-level", "INFO"]
    elif openai_route:
        binding = openai_api_binding(OPENAI_ENDPOINTS[selected])
        key = _openai_api_key(binding)
        if key.encode("ascii") in spec.prompt_file.read_bytes():
            raise ValueError("openai_api_prompt_refused: prompt contains the configured OpenAI API credential")
        key_file = _resolved_key_file(binding, prefix="openai_api")
        _key_outside_workspace(key_file, spec.worktree, prefix="openai_api")
        if spec.mode == "read-only":
            _refuse_worktree_escaping_symlinks(spec.worktree, prefix="openai_api")
        # Only the selected account's key reaches OpenCode, as a file reference in its config; no key is in the
        # environment, which OpenCode's shell tool and every command it runs inherit.
        config = _openai_config_dict(wire_route, key_file)
        probe_config = _openai_config_dict(wire_route)
        child_env = {name: value for name, value in env.items()
                     if name != "DEEPSEEK_API_KEY" and name not in _OPENAI_KEY_NAMES}
        # No saved OpenCode login applies: an empty auth map replaces auth.json, so a saved OpenAI key cannot
        # bill another account than the selected one (OpenCode 1.19.6 reads OPENCODE_AUTH_CONTENT first).
        child_env["OPENCODE_AUTH_CONTENT"] = "{}"
        argv += ["--title", "OpenAI API run", "--agent", _GEMINI_AGENT, "--print-logs", "--log-level", "INFO"]
    if spec.mode == "workspace-write":
        argv.append("--auto")
        # A pinned endpoint can select a different model from the task's requested model.
        child_env.update(git_identity_env(spec.agent, wire_route))
        sources_entry = _workspace_sources_entry(spec)
        permission = _sources_permission(*sources_tool_sets())
        if is_gemini_endpoint(selected) or openai_route:
            # A subagent's child session bills the same key, but its steps never reach this run's usage events.
            permission["task"] = "deny"
    elif spec.mode == "read-only":
        from lu_machinery.dispatcher.write_boundary import sources_command

        try:
            readers, writers = sources_tool_sets()
        except Exception as exc:
            if is_ukrainian_content_task(spec.options):
                raise ValueError("sources_mcp_unavailable: could not load the read-only Sources tools") from exc
            _LOG.warning("sources_mcp_unavailable: could not load the read-only Sources tools")
            readers, writers = (), ()
        sources_entry = {"type": "local", "command": sources_command(), "enabled": bool(readers)}
        # The OS boundary contains shell commands. ``edit`` covers edit, write and patch.
        # Read-only OpenAI API-key runs also deny bash and external_directory so model tools cannot read the
        # mounted key file (which lies outside the workspace) while OpenCode's config loader reads {file:...}.
        permission = {
            "bash": "deny" if openai_route else "allow",
            **({"external_directory": "deny"} if openai_route else {}),
            "webfetch": "allow",
            "edit": "deny",
            "task": "deny",
            **_sources_permission(readers, writers),
        }
        # Checkout config could replace the relay or override tool permissions at agent level.
        # Keep OpenCode's background plugin dependency setup offline to leave proxy capacity for webfetch.
        child_env.update(OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_PURE="1", npm_config_offline="true")
        config["share"] = "disabled"
        if probe_config is not None:
            probe_config["share"] = "disabled"
    else:
        raise ValueError(f"opencode: unsupported mode {spec.mode!r}")
    if sources_entry is not None:
        config["mcp"] = {SOURCES_SERVER: sources_entry}
        if probe_config is not None:
            probe_config["mcp"] = {SOURCES_SERVER: sources_entry}
    if config:
        child_env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config, separators=(",", ":"))
    child_env["OPENCODE_PERMISSION"] = json.dumps(permission, separators=(",", ":"))
    if is_gemini_endpoint(selected) and (refusal := _gemini_subagent_refusal(child_env, spec.worktree)):
        raise ValueError(refusal)
    if openai_route:
        probe_env = {**child_env, "OPENCODE_CONFIG_CONTENT": json.dumps(probe_config, separators=(",", ":"))}
        ro_key = key_file if spec.mode == "read-only" else None
        if refusal := _subagent_refusal(probe_env, spec.worktree, prefix="openai_api", read_only_key_file=ro_key):
            raise ValueError(refusal)
    argv += ["--", spec.prompt_file.read_text(encoding="utf-8")]
    return Invocation(argv, None, child_env, None)


def _sum_tokens(total: Any, step: Any) -> Any:
    """Add one step's token counts to the run's: integers add, mappings add by key, others keep the last value."""
    if isinstance(total, dict) and isinstance(step, dict):
        return {key: _sum_tokens(total[key], step[key]) if key in total and key in step else step.get(key, total.get(key))
                for key in (*total, *(key for key in step if key not in total))}
    if type(total) is int and type(step) is int:
        return total + step
    return step


_OPENCODE_STREAM_ATTEMPT_RE = re.compile(
    r"^timestamp=\S+\s+level=INFO\s+run=(\S+)\s+message=stream(?:\s|$)"
)
_OPENCODE_STREAM_ERROR_RE = re.compile(
    r'^timestamp=\S+\s+level=ERROR\s+run=(\S+)\s+message="stream error"(?:\s|$)'
)
_OPENCODE_SESSION_ID_RE = re.compile(r"(?:^|\s)session\.id=(\S+)")
_OPENCODE_HTTP_ERROR_RE = re.compile(r'(?:^|\s)error\.error="AI_APICallError:')


@dataclass(frozen=True)
class StreamAccounting:
    """Per-step and per-attempt token accounting extracted from one OpenCode run's stdout and stderr."""

    measured_steps: tuple[dict[str, Any], ...]
    usage: dict[str, Any] | None
    started_steps: int
    finished_steps: int
    unmeasured_finish_steps: int
    stream_attempts: int
    http_stream_errors: int
    non_http_stream_errors: int
    stderr_proven: bool
    unmeasured_requests: int | None
    truncated_json_lines: int
    saw_error: bool
    single_stdout_session: bool
    terminal_429: bool


def _is_terminal_429_error_event(event: Mapping[str, Any]) -> bool:
    """Whether one OpenCode stdout JSONL event is an ``APIError`` reporting HTTP 429."""
    if event.get("type") != "error":
        return False
    err = event.get("error")
    if not isinstance(err, dict) or err.get("name") != "APIError":
        return False
    data = err.get("data")
    if not isinstance(data, dict):
        return False
    status_code = data.get("statusCode")
    return type(status_code) is int and status_code == 429


def _is_measured_token_map(tokens: object) -> bool:
    """Whether an OpenCode ``step_finish`` token map carries valid, non-zero token counts."""
    if not isinstance(tokens, dict):
        return False
    cache = tokens.get("cache", {})
    if not isinstance(cache, dict):
        return False
    counts = (
        tokens.get("input"),
        tokens.get("output"),
        tokens.get("reasoning", 0),
        cache.get("read", 0),
        cache.get("write", 0),
    )
    if any(type(count) is not int or not 0 <= count < 2**53 for count in counts):
        return False
    return sum(counts) > 0


def _parse_stderr_stream_log(stderr: str) -> tuple[int, int, int, set[str], set[str], bool]:
    """Count OpenCode ``--print-logs --log-level INFO`` stream attempts and stream error causes on stderr."""
    attempts = http_errors = non_http_errors = 0
    run_ids: set[str] = set()
    session_ids: set[str] = set()
    missing_session_id = False
    for line in stderr.splitlines():
        if match := _OPENCODE_STREAM_ATTEMPT_RE.match(line):
            attempts += 1
            run_ids.add(match.group(1))
            if sid := _OPENCODE_SESSION_ID_RE.search(line):
                session_ids.add(sid.group(1))
            else:
                missing_session_id = True
        elif match := _OPENCODE_STREAM_ERROR_RE.match(line):
            run_ids.add(match.group(1))
            if sid := _OPENCODE_SESSION_ID_RE.search(line):
                session_ids.add(sid.group(1))
            else:
                missing_session_id = True
            if _OPENCODE_HTTP_ERROR_RE.search(line):
                http_errors += 1
            else:
                non_http_errors += 1
    return attempts, http_errors, non_http_errors, run_ids, session_ids, missing_session_id


def parse_stream_accounting(
    stdout: str,
    stderr: str = "",
    returncode: int = 0,
    final_text: str | None = None,
) -> tuple[ParsedResult, StreamAccounting]:
    """Parse one OpenCode run's stdout JSONL and ``--print-logs --log-level INFO`` stderr log.

    Every ``message=stream`` attempt on stderr that neither completed with non-zero ``step_finish``
    tokens nor failed with an HTTP error response (``AI_APICallError:``) is counted as an unmeasured
    request, alongside unmatched ``step_start`` events, missing/all-zero ``step_finish`` maps, and
    non-HTTP stream errors (such as pre-output ``ECONNRESET`` resets). When ``--print-logs`` stderr
    evidence is absent or inconsistent, ``unmeasured_requests`` stays ``None`` for failed runs so
    the credit meter fails closed (except under the time-bounded legacy pre-repair 429 audit).
    """
    text, chunks, usage, reason = None, [], None, None
    measured_steps: list[dict[str, Any]] = []
    started_steps = 0
    finished_steps = 0
    unmeasured_finish_steps = 0
    truncated_json_lines = 0
    error_events = 0
    saw_error = False
    last_event: dict[str, Any] | None = None
    stdout_sessions: set[str] = set()
    error = f"opencode exited with code {returncode}" if returncode else None
    for line in jsonl_lines(stdout):
        try:
            event = json_depth.loads(line, max_depth=512)
        except ValueError:
            if line.lstrip().startswith("{"):
                truncated_json_lines += 1
            continue
        if not isinstance(event, dict):
            continue
        last_event = event
        sid = event.get("sessionID")
        if isinstance(sid, str) and sid:
            stdout_sessions.add(sid)
        kind = event.get("type")
        part = event.get("part") or {}
        if not isinstance(part, dict):
            part = {}
        if kind == "error" or event.get("error") is not None:
            error_events += 1
            saw_error = True
            error = error or "opencode terminal error"
        if kind == "text" and isinstance(part.get("text"), str):
            chunks.append(part["text"])
        elif chunks and kind in ("tool", "tool_use", "step_start", "step_finish", "step-start", "step-finish"):
            text, chunks = "".join(chunks).strip(), []
        if kind in ("step_start", "step-start") or part.get("type") in ("step_start", "step-start"):
            started_steps += 1
        if kind in ("step_finish", "step-finish") or part.get("type") in ("step_finish", "step-finish"):
            finished_steps += 1
            reason = part.get("reason") or event.get("reason")
            if reason not in ("stop", "completed", "tool-calls"):
                error = error or "opencode terminal failure"
            raw_tokens = part.get("tokens")
            if isinstance(raw_tokens, dict):
                usage = raw_tokens if usage is None else _sum_tokens(usage, raw_tokens)
                if _is_measured_token_map(raw_tokens):
                    # Keep per-step tokens for request-threshold pricing (e.g. >272k context tiers).
                    measured_steps.append(raw_tokens)
                else:
                    unmeasured_finish_steps += 1
            else:
                unmeasured_finish_steps += 1
        state = part.get("state")
        rejected = ("rejected", "cancelled", "permission_denied", "permission_rejected")
        if kind in ("tool", "tool_use") and isinstance(state, dict) and state.get("status") in rejected:
            error = error or "opencode tool permission rejected"
    text = "".join(chunks).strip() if chunks else text
    if reason is not None and reason not in ("stop", "completed"):
        error = error or "opencode incomplete terminal outcome"
    final_error = error or (None if text else "opencode missing final response")
    dropped_starts = max(0, started_steps - finished_steps)
    stdout_unmeasured = dropped_starts + unmeasured_finish_steps
    attempts, http_errors, non_http_errors, run_ids, stderr_sessions, missing_sid = _parse_stderr_stream_log(stderr)
    single_stdout_session = len(stdout_sessions) <= 1
    sessions_consistent = (
        single_stdout_session
        and not missing_sid
        and len(stderr_sessions) == 1
        and (not stdout_sessions or stderr_sessions == stdout_sessions)
    )
    stderr_proven = (
        attempts > 0
        and len(run_ids) == 1
        and sessions_consistent
        and truncated_json_lines == 0
        and started_steps >= finished_steps
        and attempts >= started_steps
        and attempts >= len(measured_steps) + http_errors
    )
    unmeasured_requests: int | None
    if stderr_proven:
        stderr_unmeasured = attempts - len(measured_steps) - http_errors
        unmeasured_paid = max(stderr_unmeasured, stdout_unmeasured, non_http_errors)
        if final_error is not None:
            unmeasured_requests = max(
                unmeasured_paid,
                1 if (saw_error or returncode != 0 or http_errors > 0) else 0,
            )
        else:
            unmeasured_requests = unmeasured_paid
    elif final_error is None:
        # Without proven --print-logs stderr, still fail closed on a done run if stdout shows
        # dropped/zero/truncated steps or if --print-logs stderr was present yet inconsistent.
        if stdout_unmeasured > 0:
            unmeasured_requests = stdout_unmeasured
        elif truncated_json_lines > 0 or attempts > 0 or http_errors > 0 or non_http_errors > 0:
            unmeasured_requests = max(1, non_http_errors)
        else:
            unmeasured_requests = None
    else:
        # Failed runs without proven --print-logs stderr keep unmeasured_requests=None so
        # prepaid_status refuses them (except under the time-bounded legacy pre-repair 429 audit).
        unmeasured_requests = None
    step_usage: list[dict[str, Any]] = list(measured_steps)
    if (
        unmeasured_requests is not None
        and (final_error is not None or unmeasured_requests > 0)
        and (step_usage or unmeasured_requests > 0)
    ):
        step_usage.append({"unmeasured_requests": unmeasured_requests})
    parsed = ParsedResult(
        text or None,
        usage,
        final_error,
        step_usage=tuple(step_usage) if step_usage else None,
    )
    terminal_429 = (
        error_events == 1
        and last_event is not None
        and _is_terminal_429_error_event(last_event)
    )
    accounting = StreamAccounting(
        measured_steps=tuple(measured_steps),
        usage=usage,
        started_steps=started_steps,
        finished_steps=finished_steps,
        unmeasured_finish_steps=unmeasured_finish_steps,
        stream_attempts=attempts,
        http_stream_errors=http_errors,
        non_http_stream_errors=non_http_errors,
        stderr_proven=stderr_proven,
        unmeasured_requests=unmeasured_requests,
        truncated_json_lines=truncated_json_lines,
        saw_error=saw_error,
        single_stdout_session=single_stdout_session,
        terminal_429=terminal_429,
    )
    return parsed, accounting


def parse(stdout: str, stderr: str, returncode: int, final_text: str | None) -> ParsedResult:
    return parse_stream_accounting(stdout, stderr, returncode, final_text)[0]

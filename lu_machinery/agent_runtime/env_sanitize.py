"""Sanitize environment variables for spawned agent CLI processes.

Agent CLIs can run shell commands and inspect ``os.environ`` directly. The
runtime should therefore pass only ordinary process context plus the credential
for the provider being invoked, not the full orchestrator environment.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import runpy
import shutil
import signal
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

# File-path and isolated callers use this release's helper, never an installed copy.
_json_loads = runpy.run_path(str(Path(__file__).resolve().parents[1] / "common" / "json_depth.py"))["loads"]
_SENSITIVE_NAME_RE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE|CREDENTIALS?|API_?KEY|"
    r"ACCESS_?KEY|AUTH|COOKIE",
    re.IGNORECASE,
)

# Keep short random run-directory fragments such as ``pytest.bhf_56ac`` out
# of credential detection (#11326). This is a conservative detection floor,
# not a validator for the providers' complete key formats.
_MIN_KEY_BODY = 8

# Word boundaries hide keys after ``MY_``, URL-encoded ``%3D`` and literal
# ``\\n`` (#11355). Keep the existing short, boundary-delimited sk- matches,
# including ``task-sk-att``, and also detect glued bodies of at least 20
# characters. The higher glued floor preserves ordinary ``ask-codex-review``
# and ``task-summary-finalize`` paths; other prefixes retain their own floors.
_MIN_GLUED_SK_BODY = 20

_SENSITIVE_VALUE_RE = re.compile(
    r"(?:"
    rf"github_pat_[A-Za-z0-9_]{{{_MIN_KEY_BODY},}}|"
    rf"gh[pousr]_[A-Za-z0-9_]{{{_MIN_KEY_BODY},}}|"
    r"\bsk-[A-Za-z0-9_-]+|"
    rf"sk-[A-Za-z0-9_-]{{{_MIN_GLUED_SK_BODY},}}|"
    rf"xox[baprs]-[A-Za-z0-9-]{{{_MIN_KEY_BODY},}}|"
    rf"hf_[A-Za-z0-9_]{{{_MIN_KEY_BODY},}}|"
    rf"npm_[A-Za-z0-9_]{{{_MIN_KEY_BODY},}}|"
    r"AKIA[A-Z0-9]{12,}|"
    rf"AIza[A-Za-z0-9_-]{{{_MIN_KEY_BODY},}}"
    r")"
)

_SAFE_NAME_ALLOWLIST = {
    "AGENT_ALLOW_MERGE",
    "AGENT_NO_MERGE",
    "HOME",
    "LANG",
    # Dispatch-worker identity markers (#7827): the SessionStart gate reads
    # them from the worker environment to skip the
    # per-agent thread lease. Values are a task id and an agent lane name —
    # process-control metadata, never credentials.
    "LEARN_UKRAINIAN_DISPATCH_AGENT",
    "LEARN_UKRAINIAN_DISPATCH_TASK_ID",
    "LOGNAME",
    # Tool cache directories inside the task's scratch lease
    # (#10777), so caches leave the worktree. Directory paths, never
    # credentials.
    "MYPY_CACHE_DIR",
    "PATH",
    "PYTHONPYCACHEPREFIX",
    "RUFF_CACHE_DIR",
    "TMPDIR",
    "USER",
}

_SAFE_NAME_PREFIXES = (
    "AB_",
    "LC_",
    "LU_",
)

_GIT_TIMEOUT_SECONDS = 30
# `git config --unset-all` exit status when the key is not set.
_GIT_CONFIG_KEY_MISSING = 5

# Variables that could carry a push credential into a Kimi seat.
_PUSH_CREDENTIAL_NAMES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "LU_AGENT_GITHUB_TOKEN",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "SSH_AUTH_SOCK",
)

# These are process-control paths, not credentials. A task id such as
# ``task-4956`` contains the substring ``sk-`` and otherwise looks like an
# OpenAI key to the generic value redactor, so keep the tmp lease controls
# before the value-pattern filter. Their names remain narrowly allowlisted.
# The #7827 dispatch markers ride here for the same reason: a task id
# containing ``sk-`` must still reach the worker's SessionStart gate.
# Hook bootstrap paths are validated against the host binding before use.
_SAFE_VALUE_NAME_ALLOWLIST = {
    "LEARN_UKRAINIAN_DISPATCH_AGENT",
    "LEARN_UKRAINIAN_DISPATCH_TASK_ID",
    "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT",
    "MYPY_CACHE_DIR",
    "PYTHONPYCACHEPREFIX",
    "RUFF_CACHE_DIR",
    "TMPDIR",
    "LU_HOST_CONTEXT",
    "LU_PRIMARY_REPO_ROOT",
    "LU_PRODUCT_ROOT",
    "LU_PYTHON",
    "LU_RUNTIME_TMP_BASE_ROOT",
    "LU_RUNTIME_TMP_ROOT",
    "LU_TASK_EVIDENCE_DIR",
    "LU_SCRATCH_ROOT",
    "LU_X_AGENT_TRAILER",
}

# Non-credential host/task paths and control identifiers emitted by
# ``lu_machinery.dispatcher.environment.child_env``; a task id or directory
# component can contain a ``sk-`` substring without being a credential.
_DISPATCHER_SAFE_VALUE_NAMES = frozenset({
    "FLEET_COMMS_ROOT",
    "LEARN_UKRAINIAN_PYTHON",
    "LEARN_UKRAINIAN_STATE_ROOT",
    "LU_DRIVER_STATE_CLI",
    "LU_FLEET_REPO_SELECTOR_FILE",
    "LU_INBOX_WORKER",
    "LU_NODE_TOOLCHAIN_DIRS",
    "LU_PROFILE_PATH",
    "LU_REPOS_ROOT",
    "LU_SENSE_PROOF_DIR",
    "LU_STATE_ROOT",
    "LU_TASKS_DIR",
    "LU_TASK_SCRATCH",
})

# Provider auth and login variables authorized for each minimal-dispatcher agent.
# Kept distinct from ``_PROVIDER_SECRET_ALLOWLIST`` (legacy runner matrix).
DISPATCHER_PROVIDER_AUTH: dict[str, frozenset[str]] = {
    "codex": frozenset({"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"}),  # not-a-parameter: dispatcher auth allowlist
    "claude": frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR"}),  # not-a-parameter: dispatcher auth allowlist
    "cursor": frozenset({"CURSOR_API_KEY"}),  # not-a-parameter: dispatcher auth allowlist
    "grok": frozenset(),  # not-a-parameter: native OAuth only, no keys (#2133)
    "agy": frozenset({"AGY_API_KEY", "AGY_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"}),  # not-a-parameter: dispatcher auth allowlist
    "muse": frozenset({"MUSE_API_KEY", "MUSE_TOKEN"}),  # not-a-parameter: dispatcher auth allowlist
    "opencode": frozenset({"DEEPSEEK_API_KEY"}),  # not-a-parameter: dispatcher auth allowlist
}

# Launcher metadata whose names resemble credentials. Session fencing and
# context capacities are decimal counters; Git author fields are identity text.
# The dispatcher still excludes this parent context and rebuilds Git identity.
_CHILD_COUNTER_NAMES = {
    "SESSION_STREAM_FENCING_TOKEN",
    "LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS",
    "LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS",
    "LEARN_UKRAINIAN_COLD_START_BUDGET_TOKENS",
    "LEARN_UKRAINIAN_EXPECTED_MAIN_CONTEXT_WINDOW_TOKENS",
}
_CHILD_IDENTITY_NAMES = {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"}
_DRIVER_GITHUB_IDENTITY_NAMES = {
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "LU_AGENT_GITHUB_TOKEN",
    "LU_AGENT_GITHUB_APP_ID",
    "LU_AGENT_GITHUB_APP_INSTALLATION_ID",
    "LU_AGENT_GITHUB_APP_PRIVATE_KEY",
    "LU_AGENT_GITHUB_APP_PRIVATE_KEY_FILE",
}

# Claude Code's config directory. Only the Claude adapter's labelled-account
# override sets it for a claude run (#10619); see build_agent_env.
CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
# Claude Code prefers a non-empty legacy global config in that directory over
# its ``.claude.json``.
CLAUDE_LEGACY_GLOBAL_CONFIG = ".config.json"
# Claude Code's Linux machine policy root. Every machine-level policy source
# it reads (2.1.300) is under it: managed settings and their drop-ins (either
# may name a ``policyHelper`` program whose output becomes policy), managed
# MCP servers, a managed CLAUDE.md and managed rules, skills and agents.
_CLAUDE_MANAGED_SETTINGS_DIR = Path("/etc/claude-code")
# Server-delivered policy state Claude Code (2.1.300) keeps in its config
# directory: the remote managed settings and policy limits caches, their
# signatures and sync stamps, and the remote settings consent records. It
# fetches them only for a Team, Enterprise, unknown-plan or profile login, so a
# labelled account (consumer plans only, #10619) must have none.
CLAUDE_POLICY_CACHE_NAMES = (
    "remote-settings.json",
    "remote-settings.json.signature.json",
    "remote-settings.json.signature-iat.json",
    "remote-settings.json.synced-at",
    "remote-settings-consent.json",
    "remote-settings-helper-consent",
    "policy-limits.json",
    "policy-limits.json.signature.json",
    "policy-limits.json.signature-iat.json",
    "policy-limits.json.stamp.json",
)
# A profile store's entries that make Claude Code take a profile login instead
# of its config directory's credential (2.1.300): the active profile name and
# the profile configs.
CLAUDE_PROFILE_STORE_ENTRIES = ("active_config", "configs")
# The launch guard's exit status when the bound settings changed or machine
# policy appeared (EX_CONFIG).
CLAUDE_LAUNCH_GUARD_EXIT = 78

_PROVIDER_SECRET_ALLOWLIST = {
    "gemini": {  # not-a-parameter: provider key allowlist
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
    },
    "claude": {  # not-a-parameter: provider key allowlist
        "ANTHROPIC_API_KEY",
        "CLAUDE_API_KEY",
    },
    "codex": {  # not-a-parameter: provider key allowlist
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
    },
    "cursor": {  # not-a-parameter: provider key allowlist
        "CURSOR_API_KEY",
    },
    "acpx-cursor-shadow": {
        "CURSOR_API_KEY",
    },
}

# Dispatcher seats eligible for the early injected GitHub identity.
# Gemini aliases are excluded from this intermediate stage (#7020).
# The final CLI child resolves GitHub identity through child_credential_env.
GITHUB_TOKEN_SEATS = {
    "bridge",
    "claude",
    "codex",
    "cursor",
    "deepseek",
    "glm",
    "grok",
    "grok-build",
}

_PROVIDER_SAFE_NAME_ALLOWLIST = {
    # Native Muse worker plans disable updates before invoking the pinned CLI.
    "muse": {"MUSE_NO_AUTO_UPDATE"},  # not-a-parameter: provider option allowlist
    "acpx-codex-shadow": {
        # Non-secret acpx@0.13.0 auth-method selector. The literal value "1"
        # chooses the existing Codex ChatGPT login; no credential is carried
        # in this variable.
        "ACPX_AUTH_CHAT_GPT",
        # Adapter-resolved installed CLI; codex-acp otherwise launches its
        # bundled Codex, which can lag native dispatch's model support (#9273).
        "CODEX_PATH",
    },
    "acpx-claude-shadow": {
        # Adapter-resolved host Claude Code; claude-agent-acp otherwise launches
        # its bundled Claude Code, which can lag the catalogued models (#10500).
        "CLAUDE_CODE_EXECUTABLE",
        # The seat's fixed effort; ACPX has no effort flag. Never a credential.
        "CLAUDE_CODE_EFFORT_LEVEL",
        # Headless switches, as for the claude provider (#9690, #10083).
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL",
        # Tool switches the seat sets because ACPX cannot pass a tool deny.
        "CLAUDE_CODE_DISABLE_CRON",
        "CLAUDE_CODE_DISABLE_WORKFLOWS",
    },
    "acpx-grok-shadow": {
        # acpx@0.13.0 treats this as a non-secret auth-method selector:
        # the literal value "1" chooses Grok's agent-managed cached_token
        # method. It is not a cached token or credential value. Real XAI
        # API-key selectors remain outside every allowlist and are stripped.
        "ACPX_AUTH_CACHED_TOKEN",
    },
    "acpx-glm-shadow": {
        # Non-secret selector for OpenCode's advertised ACP method ID
        # ``opencode-login``. The literal value is constrained to ``1`` by
        # build_agent_env below and carries no credential material.
        "ACPX_AUTH_OPENCODE_LOGIN",
        # Fixed non-secret OpenCode policy JSON: all tools and permissions are
        # denied for the native ACP participant.
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
    },
    "acpx-gemma-shadow": {
        # Same OpenCode ACP auth selector and deny-all policy JSON as the GLM
        # seat; both values are non-secret (#6805).
        "ACPX_AUTH_OPENCODE_LOGIN",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
    },
    "acpx-deepseek-shadow": {
        # Same OpenCode ACP auth selector and deny-all policy JSON as the GLM
        # seat; the DeepSeek seat uses the native opencode ACP transport.
        "ACPX_AUTH_OPENCODE_LOGIN",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
    },
    "gemini": {  # not-a-parameter: provider option allowlist
        "GEMINI_AUTH_MODE",
    },
    # The Claude adapter disables background work (#9690) and the interactive
    # advisor (#10083) on every headless run. These are feature switches,
    # never credentials.
    "claude": {  # not-a-parameter: provider option allowlist
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL",
    },
    # CODEX_HOME must reach the codex subprocess so the V7 writer's
    # scoped config (materialized by
    # `linear_pipeline._ensure_codex_writer_home`) actually takes
    # effect. Without this allowlist entry the sanitizer dropped the
    # `env_overrides["CODEX_HOME"]` set by the codex adapter, the
    # subprocess fell back to `~/.codex/config.toml`, and writers
    # discovered the user's globally-registered MCP servers (e.g.
    # `mcp__node_repl__js`) — see writer-isolation #2228 / #2230 +
    # the 2026-05-22 ab ask-codex `codex-node-repl-leak-2026-05-22`
    # diagnosis.
    "codex": {  # not-a-parameter: provider option allowlist
        "CODEX_HOME",
    },
    # AGY_APP_DATA_DIR must reach the agy subprocess so a receipt-recording
    # review attempt (#8617) keeps its app data (OAuth token link, transcripts)
    # in the per-attempt scoped home. It is a directory path, never a
    # credential; `HOME` already passes the global safe-name allowlist.
    "agy": {  # not-a-parameter: provider option allowlist
        "AGY_APP_DATA_DIR",
    },
}


def unneeded_env_var_names(env: Mapping[str, str], provider: str, *, harness: str | None = None) -> list[str]:
    """Names to omit from dispatcher and interactive CLI child environments.

    Preserve the dispatcher's provider allowlists and GitHub seat policy.
    Codex's Claude Code transport alone needs its route-derived auth token.
    """
    dispatcher_keys = set().union(*_PROVIDER_SECRET_ALLOWLIST.values()) if provider == "dispatcher" else set()
    drop: list[str] = []
    for var_name in env:
        upper = var_name.upper()
        if provider != "dispatcher" and (
            upper == "GITHUB_TOKEN" or (upper == "GH_TOKEN" and provider.lower() not in GITHUB_TOKEN_SEATS)
        ):
            drop.append(var_name)
            continue
        if upper == "ANTHROPIC_AUTH_TOKEN" and _normalized_provider(provider) == "codex":  # not-a-parameter: harness token policy
            if harness != "claude-code":
                drop.append(var_name)
            continue
        if not (upper.endswith("_API_KEY") or upper.endswith("APIKEY")):
            continue
        if upper in dispatcher_keys or _is_provider_secret(var_name, provider):
            continue
        drop.append(var_name)
    return drop


def dispatcher_provider_auth(agent: str, *, provider: str | None = None) -> frozenset[str]:
    """Authorized auth/login env var names for one minimal-dispatcher child start."""
    if agent not in DISPATCHER_PROVIDER_AUTH:
        raise ValueError(f"unsupported_dispatcher_agent: {agent!r}")
    if agent == "opencode" and provider == "openrouter":  # not-a-parameter: OpenRouter key policy
        return frozenset({"OPENROUTER_API_KEY"})
    return DISPATCHER_PROVIDER_AUTH[agent]


def sanitize_dispatcher_env(
    env: Mapping[str, str],
    *,
    agent: str,
    provider: str | None = None,
) -> dict[str, str]:
    """Drop any secret-shaped name or sensitive value not authorized for ``agent``."""
    allowed_auth = dispatcher_provider_auth(agent, provider=provider)
    sanitized: dict[str, str] = {}
    for name, value in env.items():
        upper = name.upper()
        if upper in allowed_auth:
            sanitized[name] = value
            continue
        if _looks_sensitive_name(name):
            continue
        if _is_safe_value_name(name) or upper in _DISPATCHER_SAFE_VALUE_NAMES:
            sanitized[name] = value
            continue
        if _looks_sensitive_value(value):
            continue
        sanitized[name] = value
    return sanitized


def _normalized_provider(provider: str) -> str:
    """Map runtime provider names to sanitizer policy keys.

    Permanent seat aliases (``grok-build`` → ``grok``) resolve so historical
    call sites keep matching the native-seat policy.
    """
    from .agent_identity import normalize_seat

    bare = provider.removesuffix("-tools").lower()
    return normalize_seat(bare) or bare


def _is_safe_name(name: str) -> bool:
    upper = name.upper()
    return upper in _SAFE_NAME_ALLOWLIST or upper.startswith(_SAFE_NAME_PREFIXES)


def _is_safe_value_name(name: str) -> bool:
    return name.upper() in _SAFE_VALUE_NAME_ALLOWLIST


def _is_provider_secret(name: str, provider: str) -> bool:
    allowed = _PROVIDER_SECRET_ALLOWLIST.get(_normalized_provider(provider), set())
    return name.upper() in allowed


def _is_provider_safe_name(name: str, provider: str) -> bool:
    allowed = _PROVIDER_SAFE_NAME_ALLOWLIST.get(_normalized_provider(provider), set())
    return name.upper() in allowed


def _looks_sensitive_name(name: str) -> bool:
    return bool(_SENSITIVE_NAME_RE.search(name))


def _looks_sensitive_value(value: str) -> bool:
    return bool(_SENSITIVE_VALUE_RE.search(value))


def build_probe_env(*, provider: str, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """Use the child sanitizer's non-secret allowlists without resolving credentials.

    Version probes need process context only. They must not read a stored
    GitHub identity or copy credential-bearing Git configuration.
    """
    raw = {**os.environ, **(overrides or {})}
    return {
        name: value for name, value in raw.items()
        if not _looks_sensitive_name(name)
        and name not in {"LU_OPSEC_OVERRIDE", "LU_DRIVER_STATE_FILE"}
        and (
            _is_safe_value_name(name)
            or (
                (_is_safe_name(name) or _is_provider_safe_name(name, provider))
                and not _looks_sensitive_value(value)
            )
        )
    }


# #8645 part B: preserve PYTEST_PLUGINS so a worker that copies CI's
# `--override-ini addopts=-v` still loads the xdist cap. The agent CLI env is
# rebuilt here, so the variable must be re-applied — but only the known plugin,
# and only inside a dispatch. Any other comma-separated entry is dropped.
_DISPATCH_MARKER_ENV = "LEARN_UKRAINIAN_DISPATCH_TASK_ID"
_DISPATCH_CAP_PLUGIN = "ci.pytest_dispatch_cap"


def _dispatch_pytest_plugins(raw: Mapping[str, str]) -> str | None:
    """Return the known cap plugin, or None when it must not reach the CLI.

    The dispatch marker has to be present. Other plugin names are never
    forwarded, so an inherited ``PYTEST_PLUGINS`` cannot inject arbitrary code.
    """
    if not raw.get(_DISPATCH_MARKER_ENV, "").strip():
        return None
    plugins = [part.strip() for part in raw.get("PYTEST_PLUGINS", "").split(",") if part.strip()]
    if _DISPATCH_CAP_PLUGIN not in plugins:
        return None
    return _DISPATCH_CAP_PLUGIN


def _dispatch_pytest_pythonpath(raw: Mapping[str, str]) -> str | None:
    """Return the PYTHONPATH entries that actually host the cap plugin, or None.

    #8795: ``ci.pytest_dispatch_cap`` only resolves via pyproject.toml's
    rootdir-relative ``pythonpath = ["scripts"]``, which is inactive for a
    pytest process rooted elsewhere. ``_build_worker_env`` adds the plugin's
    real ``scripts`` directory to PYTHONPATH so it resolves regardless; this
    mirrors ``_dispatch_pytest_plugins`` to carry only that entry through the
    same rebuild, gated the same way, rather than the raw inherited value —
    an ambient PYTHONPATH must not inject an unrelated import path here.
    """
    if _dispatch_pytest_plugins(raw) is None:
        return None
    entries = [part for part in raw.get("PYTHONPATH", "").split(os.pathsep) if part]
    kept = [entry for entry in entries if (Path(entry) / "ci" / "pytest_dispatch_cap.py").is_file()]
    return os.pathsep.join(kept) if kept else None


def usable_host_gh_config_dir(path: str | None) -> str | None:
    """Return ``path`` only when it holds real gh auth material.

    Pre-#7166 / token-mode sandboxes create empty ``GH_CONFIG_DIR`` directories.
    If a parent shell inherits one of those and a no-token child passes it
    through, ``gh`` reports "not logged into any GitHub hosts" even when
    ``$HOME/.config/gh/hosts.yml`` is valid (#7472 review seats, #7166 workers).
    Reject empty or missing ``hosts.yml`` so the child falls back to the
    HOME-default config dir. Never reads or logs token values.
    """
    if not path or _looks_sensitive_value(path):
        return None
    try:
        hosts = Path(path) / "hosts.yml"
        if hosts.is_file() and hosts.stat().st_size > 0:
            return path
    except OSError:
        return None
    return None


def _isolated_git_env(
    home: str | None,
    github_token: str | None,
    host_gh_config_dir: str | None = None,
    *,
    no_credentials: bool = False,
) -> dict[str, str]:
    """Git ``--global`` config isolation for spawned agent CLIs (issue #2842).

    A stray ``git config`` write from an agent subprocess can brick git for the
    main checkout AND every linked worktree at once (e.g. ``core.bare true`` on
    the shared config). Point the subprocess's **global** config at a throwaway
    **copy** of the real one, so commit identity (``user.name`` / ``user.email``)
    and other global settings stay readable, but ``git config --global`` writes
    land in the copy instead of the developer's ``~/.gitconfig``.

    The GitHub extra header is always neutralized in the child process,
    including values inherited from system or repository config — it is where
    an embedded ``AUTHORIZATION: basic ...`` header would leak.  When an
    identity token exists, credential helpers are neutralized too and Git
    obtains the identity via a tiny ``GIT_ASKPASS`` helper that reads only the
    injected ``GH_TOKEN``.  This keeps ordinary ``git push`` working without
    exposing the operator's macOS keychain.

    When NO identity token resolves (job-host workers and read-only review
    seats: the ops account is logged in via ``gh auth login`` and no
    GH_TOKEN/App material exists), the child must still be able to ``gh pr
    create`` / ``gh pr comment`` (#7166, #7472).  In that case the host gh auth
    chain is preserved: credential helpers stay in the copied config (so
    ``gh auth git-credential`` keeps working) and ``GH_CONFIG_DIR`` is NOT
    redirected to an empty sandbox — a *usable* host ``GH_CONFIG_DIR`` (one
    with ``hosts.yml``) passes through, otherwise gh falls back to its default
    under the already-preserved ``HOME``.  Empty prior-sandbox dirs are
    rejected so nested dispatches recover.  No token value is ever logged or
    copied; gh reads its own ``hosts.yml`` at call time.

    ``no_credentials`` (Kimi seats) neutralizes credential helpers and points
    ``GH_CONFIG_DIR`` at an empty sandbox like the token case, but installs no
    ``GIT_ASKPASS``: the child has no GitHub credential at all.

    Never raises for other seats: isolation failure must not block spawning an
    agent. With ``no_credentials`` any failure raises ``OSError`` or
    ``subprocess.TimeoutExpired`` instead: an agent without credential
    isolation is not launched.
    """
    from lu_machinery.git_durability import apply_git_durability_env

    sandbox_dir: Path | None = None
    try:
        sandbox_dir = Path(tempfile.mkdtemp(prefix="lu-agent-runtime-git-"))
        sandbox_global = sandbox_dir / "agent.gitconfig"
        real_global = Path(
            os.environ.get("GIT_CONFIG_GLOBAL") or ((Path(home) if home else Path.home()) / ".gitconfig")
        )
        if real_global.is_file():
            shutil.copyfile(real_global, sandbox_global)
        elif not sandbox_global.exists():
            sandbox_global.write_text("", encoding="utf-8")
        strip_helpers = bool(github_token) or no_credentials
        keys_to_unset = ["http.https://github.com/.extraheader"]
        if strip_helpers:
            keys_to_unset.insert(0, "credential.helper")
        for key in keys_to_unset:
            unset = subprocess.run(
                ["git", "config", "--file", str(sandbox_global), "--unset-all", key],
                check=False,
                capture_output=True,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
            if no_credentials and unset.returncode not in (0, _GIT_CONFIG_KEY_MISSING):
                raise OSError(f"git config --unset-all {key} failed (exit {unset.returncode})")
        env = {
            "GIT_CONFIG_GLOBAL": str(sandbox_global),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GH_PROMPT_DISABLED": "1",
        }
        if strip_helpers:
            env.update(
                {
                    "GIT_CONFIG_COUNT": "2",
                    "GIT_CONFIG_KEY_0": "credential.helper",
                    "GIT_CONFIG_VALUE_0": "",
                    "GIT_CONFIG_KEY_1": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_1": "",
                    "GH_CONFIG_DIR": str(sandbox_dir / "gh"),
                }
            )
            Path(env["GH_CONFIG_DIR"]).mkdir(mode=0o700)
        if github_token:
            askpass = sandbox_dir / "git-askpass.sh"
            askpass.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  *Username*) printf '%s\\n' x-access-token ;;\n"
                "  *Password*) printf '%s\\n' \"$GH_TOKEN\" ;;\n"
                "  *) printf '\\n' ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            askpass.chmod(0o700)
            env["GIT_ASKPASS"] = str(askpass)
        elif not no_credentials:
            # #7166 / #7472 no-token fallback: keep the host gh auth chain
            # readable. The extraheader stays blanked even in this mode — it is
            # a secret carrier, unlike the gh hosts.yml / credential-helper
            # chain.
            env.update(
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": "",
                }
            )
            if host_gh_config_dir:
                env["GH_CONFIG_DIR"] = host_gh_config_dir
        return apply_git_durability_env(env)
    except (OSError, subprocess.TimeoutExpired):
        if no_credentials:
            if sandbox_dir is not None:
                shutil.rmtree(sandbox_dir, ignore_errors=True)
            raise
        # Isolation failure must not re-open the operator's global Git config.
        # Losing the copied commit identity is safer than falling back to an
        # interactive credential helper.
        return apply_git_durability_env(
            {
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )


def child_credential_env(
    raw: Mapping[str, str],
    provider: str,
    *,
    harness: str | None = None,
    driver_launcher: bool = False,
    cwd: Path | None = None,
) -> dict[str, str]:
    """Keep the seat's credentials; resolve GitHub identity only for workers.

    Ordinary launcher context remains available for stored login and driver
    hooks. build_agent_env further limits non-credential process context.
    Codex and GLM's derived Claude Code tokens are scoped to that transport.
    Driver launchers preserve raw GitHub variables without resolving or minting.
    Dispatched workers resolve identity as before and receive no signing key.
    """
    from .agent_github_identity import resolve_agent_github_identity
    from .retired_seat_admission import is_kimi_seat

    env = {}
    seat = _normalized_provider(provider)
    for name, value in raw.items():
        route_auth = name.upper() == "ANTHROPIC_AUTH_TOKEN" and seat in {"codex", "glm"} and harness == "claude-code"
        route_counter = (
            name == "CLAUDE_CODE_MAX_CONTEXT_TOKENS"
            and seat == "glm"
            and harness == "claude-code"
            and value.isascii()
            and value.isdecimal()
        )
        driver_identity = driver_launcher and name in _DRIVER_GITHUB_IDENTITY_NAMES
        if (
            _is_provider_secret(name, provider)
            or route_auth
            or route_counter
            or driver_identity
            # Launcher paths can contain token-shaped task names, including the
            # interpreter and shared-state anchor the launcher exports for its
            # children. The dispatcher applies its existing value filter again
            # in build_agent_env.
            or name in {"PATH", "HOME", "PWD", "LEARN_UKRAINIAN_PYTHON", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"}
            or _is_safe_value_name(name)
        ):
            env[name] = value
        elif _is_provider_safe_name(name, provider) and not _looks_sensitive_value(value):
            if not name.upper().startswith("ACPX_AUTH_") or value == "1":
                env[name] = value
        elif (
            (name in _CHILD_COUNTER_NAMES and value.isascii() and value.isdecimal())
            or (name in _CHILD_IDENTITY_NAMES and not _looks_sensitive_value(value))
            or (not _looks_sensitive_name(name) and not _looks_sensitive_value(value))
        ):
            env[name] = value

    if driver_launcher or is_kimi_seat(provider):
        identity = None
    elif cwd is not None:
        identity = resolve_agent_github_identity(environment=raw, repo_root=cwd)
    else:
        identity = resolve_agent_github_identity(environment=raw)
    if identity is not None and identity.token:
        env["GH_TOKEN"] = identity.token
        env["LU_AGENT_GITHUB_IDENTITY_SOURCE"] = identity.source or "legacy"
    return env


def build_agent_env(
    *,
    provider: str,
    model: str | None = None,
    harness: str | None = None,
    overrides: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, str]:
    """Return a scrubbed env for a spawned agent CLI.

    ``overrides`` are applied to the parent environment before sanitization so
    adapter-supplied values are subject to the same policy as inherited values.
    ``model`` is the effective model selected for this invocation, never an
    inherited parent model. Cursor Auto or an absent model has Unknown identity.
    The runner applies explicit ``InvocationPlan.env_unsets`` after this call.
    A claude run's ``CLAUDE_CONFIG_DIR`` comes only from ``overrides``; when
    set it is the run's sole credential source (no Claude API key passes).
    For a Kimi seat it raises ``KimiAdmissionRefused`` when credential
    isolation (an empty ``GH_CONFIG_DIR``, the credential-helper and GitHub
    header resets) cannot be established: no partially isolated environment
    is returned.
    """
    raw = dict(os.environ)
    if _normalized_provider(provider) == "agy":  # not-a-parameter: strip ambient AGY state
        # Only a receipt-recording review attempt's adapter override may carry
        # AGY_APP_DATA_DIR (#8617); an ambient export must not leak into an
        # ordinary dispatch.
        raw.pop("AGY_APP_DATA_DIR", None)
    raw.update(overrides or {})
    raw.pop("LU_OPSEC_OVERRIDE", None)
    # Driver state belongs to the launcher session, never child/consult agents.
    raw.pop("LU_DRIVER_STATE_FILE", None)

    credentials = child_credential_env(raw, provider, harness=harness, cwd=cwd)
    env: dict[str, str] = {}
    for name, value in credentials.items():
        # Credential admission already happened in the shared child policy.
        if _looks_sensitive_name(name) and name not in _CHILD_COUNTER_NAMES | _CHILD_IDENTITY_NAMES:
            env[name] = value
            continue

        if _is_safe_value_name(name):
            env[name] = value
            continue
        if _looks_sensitive_value(value):
            continue
        if _is_provider_safe_name(name, provider) or (
            name == "ANTHROPIC_BASE_URL"
            and _normalized_provider(provider) == "glm"  # not-a-parameter: GLM endpoint policy
            and harness == "claude-code"
        ):
            if name.upper().startswith("ACPX_AUTH_") and value != "1":
                continue
            env[name] = value
            continue
        if _looks_sensitive_name(name):
            continue
        if _is_safe_name(name):
            env[name] = value

    pytest_plugins = _dispatch_pytest_plugins(raw)
    if pytest_plugins is None:
        env.pop("PYTEST_PLUGINS", None)
    else:
        env["PYTEST_PLUGINS"] = pytest_plugins

    pytest_pythonpath = _dispatch_pytest_pythonpath(raw)
    if pytest_pythonpath is None:
        env.pop("PYTHONPATH", None)
    else:
        env["PYTHONPATH"] = pytest_pythonpath

    login_dir = (overrides or {}).get(CLAUDE_CONFIG_DIR_ENV)
    if login_dir and _normalized_provider(provider) == "claude":  # not-a-parameter: isolate bound Claude login
        # A labelled Claude account (#10619): the adapter's verified login
        # directory is the run's only credential source. The loop above never
        # admits a config directory, ambient or not, nor any Claude token
        # variable; drop the provider's API keys too. The path skips the
        # token-shape value filter, which would otherwise silently drop it.
        for name in [name for name in env if name.upper() in _PROVIDER_SECRET_ALLOWLIST["claude"]]:
            del env[name]
        env[CLAUDE_CONFIG_DIR_ENV] = login_dir

    if "PATH" not in env and "PATH" in raw and not _looks_sensitive_value(raw["PATH"]):
        env["PATH"] = raw["PATH"]
    if "HOME" not in env and "HOME" in raw and not _looks_sensitive_value(raw["HOME"]):
        env["HOME"] = raw["HOME"]

    # Git-config isolation (#2842) — applied last so it always wins; agents
    # cannot persist a repo-bricking core.bare write into system/global config.
    from .retired_seat_admission import is_kimi_seat

    # Retired Kimi inputs keep the no-push protection. They get no GitHub identity, no
    # credential helper, an empty gh config, and every push URL rewritten below.
    no_push = is_kimi_seat(provider)
    token = credentials.get("GH_TOKEN")
    if no_push:
        for name in _PUSH_CREDENTIAL_NAMES:
            env.pop(name, None)

    try:
        isolation = _isolated_git_env(
            env.get("HOME") or raw.get("HOME"),
            token,
            host_gh_config_dir=None if no_push else usable_host_gh_config_dir(raw.get("GH_CONFIG_DIR")),
            no_credentials=no_push,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:  # raised only for a Kimi seat
        from .retired_seat_admission import KimiAdmissionRefused, format_refusal

        failure = f"a launch whose credential isolation could not be established ({exc})"
        raise KimiAdmissionRefused(format_refusal(provider, [failure])) from exc
    env.update(isolation)

    # Inherited GIT_* values are scrubbed above. Recreate both identities from
    # this lane after isolation so a driver's identity cannot leak to workers.
    from lu_machinery.lib.git_identity import git_identity_env

    env.update(git_identity_env(provider, model))

    # Git reads this process-scoped config for ordinary child invocations,
    # including shell and Python subprocess wrappers. pushInsteadOf affects only
    # push; reviewers still need local clone/fetch for tests. Append after
    # identity isolation so its GIT_CONFIG_COUNT entries cannot replace this
    # rewrite. It prevents accidental pushes by ordinary git invocations, not
    # publication by code that edits its own environment. Reviewer-run Python,
    # scripts, or HTTP can publish with host credentials: a child can override
    # its git config to push, or call GitHub APIs directly. The deny list,
    # publish hook, and rewrite stop ordinary command forms only.
    if (
        _normalized_provider(provider) in {"claude", "grok"}  # not-a-parameter: read-only push protection
        and overrides
        and overrides.get("LU_CLAUDE_READ_ONLY_GIT_PUSH_BLOCK") == "1"
    ):
        _append_push_rewrite(env, "file:///dev/null/claude-read-only/")
    if no_push:
        PUSH_BLOCK_URL = "kimi-push-disabled://delegate-pushes-after-the-content-check"

        _append_push_rewrite(env, f"{PUSH_BLOCK_URL}/")

    return env


def _append_push_rewrite(env: dict[str, str], target: str) -> None:
    """Rewrite every push URL to ``target`` through process-scoped git config."""
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    for prefix in ("https://", "http://", "ssh://", "git://", "git@", "file://", "/", "./", "../", "~"):
        env[f"GIT_CONFIG_KEY_{count}"] = f"url.{target}.pushInsteadOf"
        env[f"GIT_CONFIG_VALUE_{count}"] = prefix
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    env["GIT_TERMINAL_PROMPT"] = "0"


def _print_unneeded_env_var_names(provider: str, *, harness: str | None = None) -> int:
    """Print variable names the CLI child should omit for ``provider``."""
    for var_name in unneeded_env_var_names(os.environ, provider, harness=harness):
        if var_name.isidentifier():
            sys.stdout.write(f"{var_name}\n")
    return 0


# --- Labelled Claude account: settings inputs bound to the launch (#10619) ---

# These digests are change-detection fingerprints the launch guard recomputes
# and compares, never stored credentials. A parsed JSON selection can hold the
# login's tokens, so its fingerprint is scrypt, a password KDF, and the digest
# on the guard's argv stays costly to invert; file bytes and the combined
# inputs use BLAKE2b. Each purpose has its own fixed public domain (a BLAKE2b
# personalization, at most 16 bytes, or the scrypt salt), so the same bytes
# give a different digest for each purpose.
_FILE_DIGEST_PERSON = b"lu-launch-file"
_INPUTS_DIGEST_PERSON = b"lu-launch-inputs"
_SELECTION_DIGEST_SALT = b"lu-launch-select"


def _blake2b_256(person: bytes, data: bytes = b"") -> hashlib.blake2b:
    return hashlib.blake2b(data, digest_size=32, person=person)


def claude_fingerprints_match(left: str, right: str) -> bool:
    """Constant-time equality of two launch fingerprints, whatever text either holds.

    ``surrogatepass`` encodes every ``str``, including an argument the OS
    could not decode, one-to-one, so a malformed value compares unequal
    instead of raising.
    """
    return hmac.compare_digest(left.encode("utf-8", "surrogatepass"), right.encode("utf-8", "surrogatepass"))


def _file_fingerprint(path: Path) -> str:
    """A content digest of ``path`` as Claude Code would read it, or why there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unreadable"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "not_regular"
        digest = _blake2b_256(_FILE_DIGEST_PERSON)
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return "unreadable"
    finally:
        os.close(fd)


def _canonical_digest(value: object) -> str:
    """scrypt of ``value``'s canonical JSON (the scrypt paper's interactive cost)."""
    data = json.dumps(value, sort_keys=True).encode()
    return hashlib.scrypt(data, salt=_SELECTION_DIGEST_SALT, n=1 << 14, r=8, p=1, dklen=32).hex()


def _json_fingerprint(path: Path, select: Callable[[object], object]) -> str:
    """A digest of the part of a JSON file ``select`` picks, or why there is none."""
    fingerprint = _file_fingerprint(path)
    if len(fingerprint) != 64:
        return fingerprint
    try:
        data = _json_loads(path.read_bytes(), max_depth=512)
    except (OSError, ValueError):
        return "invalid"
    return _canonical_digest(select(data))


def _global_config_inputs(data: object) -> object:
    """The global config's ``env`` map and login account and organisation: Claude Code rewrites the rest."""
    if not isinstance(data, dict):
        return "invalid"
    account = data.get("oauthAccount")
    if isinstance(account, dict):
        account = {key: account.get(key) for key in ("accountUuid", "organizationUuid")}
    return {"env": data.get("env"), "oauthAccount": account}


def claude_credential_fingerprint(record: object) -> str:
    """The identity of a login's credential: a digest of its whole ``claudeAiOauth`` record (#10619).

    The record holds the token a labelled account's plan was classified for
    and the subscription type Claude Code stored with it; a refresh or a
    replacement changes it.
    """
    return _canonical_digest(record)


_CLAUDE_PARENT_PIN = "LU_CLAUDE_PARENT_PIN"


def claude_writer_config(env: dict[str, str], login: Path, access: Path, *, default: bool) -> str:
    """Keep CLI writes in task scratch, following the timer's access record by name.

    Link the existing worker settings and session stores, never the renewable
    credential or other files an earlier worker left in the login directory.
    """
    view = Path(tempfile.mkdtemp(prefix="claude-", dir=env["LU_TASK_SCRATCH"]))
    (view / ".credentials.json").symlink_to(access / ".credentials.json")
    config = login.parent if default else login
    (view / ".claude.json").symlink_to(config / ".claude.json")
    for name in ("settings.json", CLAUDE_LEGACY_GLOBAL_CONFIG):
        (view / name).symlink_to(login / name)
    for name in ("projects", "skills", "commands", "hooks", "agents", "plugins", "CLAUDE.md", "rules", "settings.local.json"):
        if (login / name).exists():
            (view / name).symlink_to(login / name)
    env["CLAUDE_CONFIG_DIR"] = str(view)
    # The same marker also recognizes pins inherited from pre-upgrade parents.
    env[_CLAUDE_PARENT_PIN] = _canonical_digest([None, str(view)])
    return str(view)


def without_parent_claude_login(env: Mapping[str, str]) -> dict[str, str]:
    """Never use a parent's CLI login to authenticate a child. Other ambient conflicts still refuse."""
    result = dict(env)
    pin = result.pop(_CLAUDE_PARENT_PIN, None)
    if pin and claude_fingerprints_match(pin, _canonical_digest([
        result.get("CLAUDE_CODE_OAUTH_TOKEN"), result.get("CLAUDE_CONFIG_DIR")
    ])):
        result.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        result.pop("CLAUDE_CONFIG_DIR", None)
    return result


def claude_access_record(record: dict) -> dict:
    """The selected login as seen by a confined run. No other key or unrelated credential enters."""
    return {key: record[key] for key in ("accessToken", "expiresAt", "scopes", "subscriptionType", "rateLimitTier")
            if key in record}


def claude_login_credential_fingerprint(login_dir: str) -> str:
    """``claude_credential_fingerprint`` of the credential in ``login_dir`` now, or why there is none."""
    return _json_fingerprint(
        Path(login_dir) / ".credentials.json",
        lambda data: data.get("claudeAiOauth") if isinstance(data, dict) else "invalid",
    )


def claude_profile_store_dirs(environ: Mapping[str, str]) -> list[Path]:
    """Every profile store Claude Code may read under ``environ`` (2.1.300, #10619).

    It takes ``ANTHROPIC_CONFIG_DIR``, else ``$XDG_CONFIG_HOME/anthropic``,
    else ``$HOME/.config/anthropic``; each one ``environ`` sets is listed, so
    a check holds whichever the CLI's own environment keeps.
    """
    named, xdg, home = (environ.get(name, "").strip() for name in ("ANTHROPIC_CONFIG_DIR", "XDG_CONFIG_HOME", "HOME"))
    stores = [Path(named) if named else None, Path(xdg) / "anthropic" if xdg else None]
    stores.append(Path(home) / ".config" / "anthropic" if home else None)
    return list(dict.fromkeys(store for store in stores if store is not None))


def claude_machine_policy_state() -> str:
    """Whether this host has machine-level Claude Code policy (#10619): ``absent``, ``present`` or ``unavailable``.

    ``absent`` only when the machine policy root does not exist or is a plain
    empty directory; anything else in its place, or any entry in it, is
    ``present``. Presence, not content, decides: a policy helper's output
    cannot be bound to a launch, so a labelled account runs only without any.
    """
    try:
        info = os.lstat(_CLAUDE_MANAGED_SETTINGS_DIR)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unavailable"
    if not stat.S_ISDIR(info.st_mode):
        return "present"
    try:
        with os.scandir(_CLAUDE_MANAGED_SETTINGS_DIR) as entries:
            return "absent" if next(entries, None) is None else "present"
    except OSError:
        return "unavailable"


def _checkout_settings_roots(cwd: Path) -> list[Path]:
    """Every directory whose ``.claude`` project or local settings a run in ``cwd`` may load.

    The working directory, its Git top level and, for a linked worktree, the
    main checkout (whose local file Claude Code also reads). Read from the
    ``.git`` files themselves, so the adapter and the launch guard find the
    same roots whatever ``git`` their ``PATH`` resolves.
    """
    roots = [cwd]
    for top in (cwd, *cwd.parents):
        marker = top / ".git"
        if marker.is_dir():
            roots.append(top)
            break
        if marker.is_file():
            roots.append(top)
            try:
                pointer = marker.read_text(encoding="utf-8").strip()
                gitdir = top / pointer.removeprefix("gitdir:").strip()
                common = gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()
                roots.append(common.resolve().parent)
            except (OSError, ValueError):
                pass
            break
    return list(dict.fromkeys(roots))


def claude_labelled_inputs_digest(
    *, login_dir: str, cwd: Path, settings: str, setting_sources: str, environ: Mapping[str, str],
    projected_credential: str | None = None, projected_login_dir: str | None = None,
) -> str:
    """One digest over every input a labelled run's verification depended on (#10619).

    The run's ``--settings`` and ``--setting-sources`` values and login
    directory; that directory's user settings, global config ``env`` map and
    login account and organisation, legacy global config, credential record
    (the exact credential whose plan was classified) and server-delivered
    policy state (absent when verified); the profile stores ``environ`` (the
    run's environment) points Claude Code at; and the checkout's project and
    local settings files. The adapter binds it into the plan;
    ``run_claude_launch_guard`` recomputes it immediately before the CLI
    starts. Machine policy is no input: a labelled run requires none
    (``claude_machine_policy_state``), checked on its own at each step.
    """
    login, cwd = Path(login_dir), cwd.resolve()  # the guard sees the physical working directory
    inputs = {
        "settings": settings,
        "setting_sources": setting_sources,
        "login_dir": projected_login_dir or login_dir,
        "user_settings": _file_fingerprint(login / "settings.json"),
        "global_config": _json_fingerprint(login / ".claude.json", _global_config_inputs),
        "legacy_global_config": _file_fingerprint(login / CLAUDE_LEGACY_GLOBAL_CONFIG),
        "credential": projected_credential or claude_login_credential_fingerprint(login_dir),
        "policy_caches": {name: _file_fingerprint(login / name) for name in CLAUDE_POLICY_CACHE_NAMES},
        "profile_stores": {
            str(store / name): _file_fingerprint(store / name)
            for store in claude_profile_store_dirs(environ)
            for name in CLAUDE_PROFILE_STORE_ENTRIES
        },
        "checkout": {
            str(root / ".claude" / name): _file_fingerprint(root / ".claude" / name)
            for root in _checkout_settings_roots(cwd)
            for name in ("settings.json", "settings.local.json")
        },
    }
    if projected_login_dir:
        inputs["writer_origin"] = login_dir
    elif _CLAUDE_PARENT_PIN in environ:
        # Keep the original account in the guard, even though CLI cache writes
        # stay in scratch. Bind the source and reject even broken policy links.
        from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused, _refuse_policy_caches

        try:
            origin = (login / ".claude.json").readlink().parent
            inputs["writer_origin"] = str(origin)
            for directory in (origin, login):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    _refuse_policy_caches(fd)
                finally:
                    os.close(fd)
        except (OSError, ClaudeAccountRefused):
            return "unavailable"
    return _inputs_digest(inputs)


def _inputs_digest(inputs: Mapping[str, object]) -> str:
    """BLAKE2b-256 of the labelled run's collected input fingerprints, in canonical JSON."""
    return _blake2b_256(_INPUTS_DIGEST_PERSON, json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _option_value(argv: list[str], name: str) -> str | None:
    """The value after ``name`` among ``argv``'s options (before any ``--``)."""
    options = argv[: argv.index("--")] if "--" in argv else argv
    return options[options.index(name) + 1] if name in options[:-1] else None


def run_claude_launch_guard(argv: list[str]) -> None:
    """Exec the labelled Claude CLI only on unchanged bound inputs and no machine policy (#10619).

    ``argv`` is ``<digest> -- <claude argv>``. Runs in the spawned process
    itself, with the run's own environment, so every launch (first spawn,
    retry, failover rebuild, resume) re-checks just before the CLI reads its
    files. On a mismatch, or with machine policy present, it prints
    the registered code and exits ``CLAUDE_LAUNCH_GUARD_EXIT``; nothing else is
    printed.
    """
    digest, separator, cmd = (argv[0], argv[1], argv[2:]) if len(argv) > 2 else ("", "", [])
    login_dir = os.environ.get(CLAUDE_CONFIG_DIR_ENV)
    settings = _option_value(cmd, "--settings")
    sources = _option_value(cmd, "--setting-sources")
    if (
        separator != "--"
        or not cmd
        or not login_dir
        or settings is None
        or sources is None
        or not claude_fingerprints_match(
            claude_labelled_inputs_digest(
                login_dir=login_dir, cwd=Path.cwd(), settings=settings, setting_sources=sources, environ=os.environ
            ),
            digest,
        )
        or claude_machine_policy_state() != "absent"
    ):
        os.write(2, b"CLAUDE_ACCOUNT_REFUSED: claude_account_settings_changed\n")
        os._exit(CLAUDE_LAUNCH_GUARD_EXIT)
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Print API-key names a child env must drop.")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--harness", help="Effective child harness, including the Codex Claude Code route.")
    parser.add_argument(
        "--driver-launcher", action="store_true", help="Preserve the driver's raw GitHub identity without resolution."
    )
    parser.add_argument(
        "--exec", dest="command", nargs=argparse.REMAINDER, help="Exec the CLI with the shared seat credential policy."
    )
    parser.add_argument("--check-helper", action="store_true", help="Check the helper before supervising a child.")
    # Parse only our options. argparse's REMAINDER still interprets a later
    # literal --; the provider owns every argument after this boundary.
    arguments = sys.argv[1:]
    boundary = next((index for index, value in enumerate(arguments) if value in {"--exec", "--"}), len(arguments))
    args = parser.parse_args(arguments[:boundary])
    args.command = arguments[boundary + 1 :] if boundary < len(arguments) else None
    if args.check_helper or args.command:
        try:
            # Match the exec path's import closure before the shell claims a
            # lease. Import errors must not expose their exception diagnostics.
            from . import agent_github_identity, retired_seat_admission

            # Resolve the same members as the child policy without minting.
            for module, member in (
                (agent_github_identity, "resolve_agent_github_identity"),
                (retired_seat_admission, "is_kimi_seat"),
            ):
                getattr(module, member)

            if args.check_helper:
                raise SystemExit(0)
            exec_cwd = Path.cwd()
            in_git_checkout = any(
                (parent / ".git").is_dir() or (parent / ".git").is_file() for parent in (exec_cwd, *exec_cwd.parents)
            )
            child = child_credential_env(
                os.environ,
                args.provider,
                harness=args.harness,
                driver_launcher=args.driver_launcher,
                cwd=exec_cwd if (not args.driver_launcher and in_git_checkout) else None,
            )
            # The launcher's module bootstrap sets no PYTHONPATH pin; drop any ambient value so the child never inherits one.
            child.pop("PYTHONPATH", None)
            # exec preserves ignored signals; undo Python's startup defaults.
            for signal_name in ("SIGPIPE", "SIGXFSZ"):
                if (signal_number := getattr(signal, signal_name, None)) is not None:
                    signal.signal(signal_number, signal.SIG_DFL)
            os.execvpe(args.command[0], args.command, child)
        except Exception as exc:
            # Identity errors and executable diagnostics can contain secrets.
            sys.stderr.write(f"launcher child environment refused: {type(exc).__name__}\n")
            raise SystemExit(1) from None
    raise SystemExit(_print_unneeded_env_var_names(args.provider, harness=args.harness))

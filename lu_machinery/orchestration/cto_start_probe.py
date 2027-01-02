"""Report readiness of a configured CTO provider with read-only checks."""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.session_supervisor import cto_start_policy

if TYPE_CHECKING:
    from lu_machinery.host_context import HostContext

# The only scripts sourced here are the package's own function definitions.
# The rendered workspace launcher and selector profile are executable inputs to
# a real start. The probe reads the former as data and uses the caller's host binding.
_SHELL = r'''
package=$1; shift
source "$package/lib/lu-start-cto.workspace.sh" || exit 3
source "$package/lib/launcher_core.sh" || exit 3
project_python_run() {
  local interpreter=$1; shift
  project_python_command "$interpreter" || return
  "$interpreter" -B "${PROJECT_PYTHON_COMMAND[@]:1}" "$@"
}
probe_claude_weekly() {
  export CLAUDE_CONFIG_DIR=$1
  launcher_claude_weekly_gate -B || return
  printf '%s\n' "$LC_CLAUDE_WEEKLY_PCT"
}
probe_codex() {
  source "$package/launchers/codex.sh" || return 3
  LC_CTO_ACCOUNT=$1 LC_SESSION_ROOT=$PWD
  # Verify deployment with the same installed runtime the host start uses.
  if ! "$LU_PYTHON" -IB -m lu_machinery.agent_deploy --workspace --project-root "$PWD" \
      --check --require-codex-cto >/dev/null 2>&1; then
    echo CTO_CODEX_WORKSPACE_UNVERIFIED >&2
    return 3
  fi
  launcher_codex_cto_route || return
  local profile
  profile=$("$LU_PYTHON" -IB "$package/lib/context_profiles.py" \
    --profile native_codex_cto --model "$LC_MODEL" --seat cto) || return 3
  LEARN_UKRAINIAN_TRUSTED=$(jq -er 'if .trusted then "1" else "0" end' <<< "$profile") || return 3
  LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS=$(jq -er .auto_compact_capacity_tokens <<< "$profile") || return 3
  launcher_codex_cto_config && launcher_codex_cto_account_check && launcher_codex_cto_verify_native
}
probe_grok() {
  source "$package/launchers/grok.sh" || return 3
  LC_SESSION_ROOT=$PWD LC_GROK_CTO=1
  launcher_grok_cto_route || return
  local profile
  profile=$("$LU_PYTHON" -IB "$package/lib/context_profiles.py" \
    --profile native_grok_cto --model xai-grok5 --seat cto) || return 3
  LEARN_UKRAINIAN_TRUSTED=$(jq -er 'if .trusted then "1" else "0" end' <<< "$profile") || return 3
  [ "$LEARN_UKRAINIAN_TRUSTED" = 1 ] || { echo CTO_GROK_PROFILE_UNTRUSTED >&2; return 3; }
  launcher_grok_cto_home && launcher_grok_cto_trust && launcher_grok_cto_binary
}
"$@"
'''
_REFUSAL = re.compile(
    r"^(?:Error: |CODEX_ACCOUNT_REFUSED: )?"
    r"(CTO_[A-Z_]+|FAST_MODEL_REFUSED|GROK_UKRAINIAN_REFUSED|cto-codex-[a-z-]+|codex_account_[a-z_]+)(?=[:\s]|$)",
    re.MULTILINE,
)


class Check(TypedDict):
    code: str
    ok: bool
    detail: str


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check whether the selected CTO provider passes its read-only preflight.\n"
        "Use in the configured host launch environment before a handoff or install readiness decision.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -m lu_machinery.orchestration.cto_start_probe --provider claude
  .venv/bin/python -m lu_machinery.orchestration.cto_start_probe --provider codex --workspace /work/cto
Outputs: One JSON object on stdout. No sessions are started and no leases or files are changed.
Readiness covers the provider's read-only gates. Transport execution, Claude trust changes and launch
coordination take place only during a real start.
Exit codes: 0 ready; 3 a check failed; 2 invalid command usage.
Related: lu_machinery/lib/lu-start-cto.workspace.sh; machinery #2649.""",
    )
    parser.add_argument("--provider", choices=("claude", "codex", "grok"), required=True, help="CTO provider to check.")  # not-a-parameter: fixed CTO provider CLI choices
    parser.add_argument("--workspace", type=Path, help="Absolute CTO workspace path, e.g. /work/cto. "
                        "Defaults to the configured CTO workspace.")
    parser.add_argument("--format", choices=("json",), default="json", help="Verdict format (default: json).")
    return parser


def _call(workspace: Path, function: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS"} and not key.startswith("BASH_FUNC_")}
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        ["timeout", "-k", "2s", "55s", "bash", "--noprofile", "--norc", "-c", _SHELL, "cto-start-probe",
         str(machinery_path("lib/launcher_core.sh").parents[1]), function, *args],
        cwd=workspace, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        errors="replace", timeout=60, check=False,
    )


def _check(workspace: Path, code: str, function: str, *args: str) -> Check:
    try:
        result = _call(workspace, function, *args)
    except (OSError, subprocess.SubprocessError):
        return {"code": code, "ok": False, "detail": "Check could not complete."}
    ok = result.returncode == 0
    detail = "Passed." if ok else "Refused by the shared start check."
    if code == "claude-weekly-usage" and ok:
        usage = result.stdout.strip()
        if usage == "unknown":
            ok = False
            detail = "Weekly usage unknown. The launcher can start with a warning."
        elif usage == "override":
            detail = "Weekly stop bypassed by the operator override."
        elif re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", usage):
            detail = f"Weekly usage {usage}%."
    elif code == "claude-weekly-usage" and result.returncode == 7:
        detail = "The Claude weekly usage stop refused launch."
    if not ok and (refused := _REFUSAL.search(result.stderr)):
        code = refused[1]
        if code in {"CTO_GROK_UNOPENED", "CTO_GROK_WORKSPACE_UNTRUSTED", "FAST_MODEL_REFUSED", "GROK_UKRAINIAN_REFUSED"}:
            line = next((entry.strip() for entry in result.stderr.splitlines() if code in entry), "")
            if line:
                detail = line
    return {"code": code, "ok": ok, "detail": detail}


def probe(provider: str, workspace: Path | None) -> list[Check]:
    try:
        policy = cto_start_policy(Path.home() / ".local/bin/lu-start-cto")
        root = Path(policy["REPO"])
        if (not root.is_absolute() or str(root) != policy["REPO"] or root.resolve(strict=True) != root
                or root == root.parent or not root.is_dir()
                or any((path / ".git").exists(follow_symlinks=False) for path in (root, *root.parents))
                or (workspace is not None and workspace != root)):
            raise ValueError("unverified CTO workspace")
    except (KeyError, OSError, RuntimeError, ValueError):
        return [{"code": "cto-start-policy-unverified", "ok": False, "detail": "CTO workspace policy unavailable."}]

    checks: list[Check] = []
    if provider == "codex":
        checks.extend((
            _check(root, "CTO_CODEX_OPT_IN_REQUIRED", "cto_start_codex_opt_in", policy["CODEX_ENABLED"]),
            _check(root, "CTO_CODEX_LAUNCHER_UNAVAILABLE", "cto_start_codex_launcher",
                   policy["CODEX_ACCOUNT"], policy["CODEX_LAUNCHER"]),
        ))
    if provider == "codex" and all(check["ok"] for check in checks[:2]):
        checks.append(_check(root, "cto-codex-native", "probe_codex", policy["CODEX_ACCOUNT"]))
    if provider == "grok":  # not-a-parameter: fixed CTO provider discriminator
        grok_launcher = str(machinery_path("start-grok-cto.sh"))
        checks.append(_check(root, "CTO_GROK_LAUNCHER_UNAVAILABLE", "cto_start_grok_launcher", grok_launcher))
        if checks[0]["ok"]:
            checks.append(_check(root, "cto-grok-native", "probe_grok"))
    checks.append(_check(root, "cto-role-readable", "cto_start_role", str(Path(policy["CFG"]) / "CTO-ROLE-PROMPT.txt")))
    if provider == "claude":
        launcher = Path(policy["LAUNCHER"])
        try:
            available = (
                launcher.is_absolute() and str(launcher) == policy["LAUNCHER"]
                and not launcher.is_symlink() and launcher.resolve(strict=True) == launcher
                and launcher.is_file() and os.access(launcher, os.X_OK)
            )
        except (OSError, RuntimeError):
            available = False
        checks.append({"code": "claude-launcher", "ok": available, "detail": "Package launcher availability."})
        try:
            selected = _call(root, "cto_start_saved_account", str(Path(policy["CFG"]) / "claude-account"))
            account = selected.stdout.strip()
            if selected.returncode != 0 or account not in {"a", "b"}:
                raise ValueError("unverified account")
            directory = policy["ACCOUNT_" + account.upper()]
        except (KeyError, OSError, ValueError, subprocess.SubprocessError):
            checks.append({"code": "claude-account", "ok": False, "detail": "Account selection unavailable."})
        else:
            checks.append(_check(root, "claude-account", "cto_start_claude_auth", account, directory))
            checks.append(_check(root, "claude-weekly-usage", "probe_claude_weekly", directory))
    return checks


def pause_remaining(context: HostContext) -> float:
    """Both full and cleanup-only pauses defer a new start."""
    from lu_machinery.common.github_client import loads_strict_json

    path = context.cto.lane_pause_file
    if path is None:
        return 0.0
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return 0.0
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError
        lanes = loads_strict_json(raw, max_depth=16)["lanes"]
        if not isinstance(lanes, dict):
            raise ValueError
        if "cto" not in lanes:
            return 0.0
        lane = lanes["cto"]
        until = datetime.fromisoformat(lane["until"])
        if until.tzinfo is None or any(type(lane.get(key, False)) is not bool
                                      for key in ("cleanup_until_handoff", "handoff_done")):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("CTO_PAUSE_UNVERIFIED") from exc
    return max(0.0, (until - datetime.now(UTC)).total_seconds())


def _report(provider: str, checks: list[Check]) -> int:
    ready = bool(checks) and all(check["ok"] for check in checks)
    print(json.dumps({
        "provider": provider,
        "ready": ready,
        "checks": checks,
        "release": version("lu-machinery"),
        "checked_at": datetime.now(UTC).isoformat(),
    }))
    return 0 if ready else 3


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.workspace is not None and not args.workspace.is_absolute():
        parser.error("--workspace must be absolute")
    return _report(args.provider, probe(args.provider, args.workspace))


if __name__ == "__main__":
    raise SystemExit(main())

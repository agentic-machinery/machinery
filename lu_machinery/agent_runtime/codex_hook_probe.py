#!/usr/bin/env python3
"""Empirically probe which Codex edit paths fire project hooks.

The probe creates a temporary trusted Git repo under /private/tmp, installs a
minimal .codex/hooks.json, and runs nested `codex exec` prompts that ask Codex
to write through Bash and apply_patch. The hook records every payload it sees
and can exit 2 for selected tools to test whether Codex blocks the operation.
"""

from __future__ import annotations

import argparse
import json
import os
import selectors
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.codex_accounts import (
    CODEX_SUBSCRIPTION_ACCOUNTS,
    codex_account_env,
    codex_account_home,
    resolve_codex_account_label,
)
from lu_machinery.agent_runtime.jsonl import jsonl_lines
from lu_machinery.common import json_depth
from lu_machinery.review.model_catalog import (
    ModelCatalogError,
    codex_dispatch_models,
    routing_model,
)

DEFAULT_TIMEOUT_SECONDS = 180
TEMP_PARENT = Path("/private/tmp") if Path("/private/tmp").is_dir() else Path(tempfile.gettempdir())


class CtoCodexRefused(ValueError):
    """A Codex CTO preflight failure that is safe to show to the operator."""


def cto_codex_home(account: str, workspace: Path) -> Path:
    """Resolve the selected subscription home without substituting credentials."""
    label = resolve_codex_account_label(account)
    if label not in CODEX_SUBSCRIPTION_ACCOUNTS or any(
        os.environ.get(key) for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL")
    ):
        raise CtoCodexRefused("cto-codex-auth-conflict")
    home = codex_account_home(label)
    try:
        info = home.lstat()
        if (
            not home.is_absolute() or home.resolve(strict=True) != home or home.is_relative_to(workspace)
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or ("CODEX_HOME" in os.environ and Path(os.environ["CODEX_HOME"]) != home)
        ):
            raise CtoCodexRefused("cto-codex-home-conflict")
    except (OSError, RuntimeError) as exc:
        raise CtoCodexRefused("cto-codex-home-unavailable") from exc
    codex_account_env(label, os.environ)
    return home


def _app_server_inventory(binary: str, workspace: Path, cli_config: list[str]) -> dict[int, Any]:
    """Read effective state from the selected CLI, without making a model request."""
    executable = Path(binary)
    if not (
        executable.is_absolute() and executable.name == "codex"
        and executable.is_file() and os.access(executable, os.X_OK)
    ):
        raise CtoCodexRefused("cto-codex-executable-unverified")
    requests = [
        {"id": 0, "method": "initialize", "params": {
            "clientInfo": {"name": "machinery-cto-start", "version": "1"}, "capabilities": {"experimentalApi": True},
        }},
        {"method": "initialized"},
        {"id": 1, "method": "hooks/list", "params": {"cwds": [str(workspace)]}},
        {"id": 2, "method": "config/read", "params": {"cwd": str(workspace), "includeLayers": False}},
        {"id": 3, "method": "account/read", "params": {"refreshToken": False}},
    ]
    results: dict[int, Any] = {}
    # The launcher selects this absolute executable and supplies the fixed
    # seat settings. Pass them as argv without evaluating shell text.
    with subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [executable, *cli_config, "app-server", "--strict-config"],
        cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            assert proc.stdin is not None and proc.stdout is not None
            request_data = b"".join(json.dumps(message).encode() + b"\n" for message in requests)
            stdin_fd = proc.stdin.fileno()
            os.set_blocking(stdin_fd, False)
            if os.write(stdin_fd, request_data) != len(request_data):
                raise CtoCodexRefused("cto-codex-inventory-write-incomplete")
            deadline = time.monotonic() + 10
            pending = b""
            size = 0
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline and selector.select(max(0, deadline - time.monotonic())):
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    size += len(chunk)
                    if not chunk or size > 1_048_576:
                        break
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        message = json_depth.loads(line, max_depth=64)
                        index = message.get("id")
                        if type(index) is int and 0 <= index <= 3:
                            if index in results or not isinstance(message.get("result"), dict):
                                raise CtoCodexRefused("cto-codex-inventory-invalid")
                            results[index] = message["result"]
                    if len(results) == 4:
                        return results
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    raise CtoCodexRefused("cto-codex-inventory-unavailable")


def verify_cto_codex(binary: str, workspace: Path, cli_config: list[str]) -> None:
    """Check that the exact rendered policy is enabled and trusted by the CLI."""
    hooks_path = workspace / ".codex/hooks.json"
    try:
        results = _app_server_inventory(binary, workspace, cli_config)
        account = results[3].get("account")
        if (
            results[0]["codexHome"] != os.environ["CODEX_HOME"]
            or results[3].get("requiresOpenaiAuth") is not True
            or not isinstance(account, dict)
            or account.get("type") != "chatgpt"
        ):
            raise CtoCodexRefused("cto-codex-account-unverified")
        config = results[2]["config"]
        if (config.get("projects") or {}).get(str(workspace), {}).get("trust_level") != "trusted":
            raise CtoCodexRefused("cto-codex-workspace-untrusted")
        features = config["features"]
        if (
            features.get("code_mode") is not True or features.get("hooks") is not True
            or config.get("model_context_window") is not None
            or config.get("model_catalog_json") is not None
            or config.get("model_provider") != "openai"
            or config.get("service_tier") != "default"
        ):
            raise CtoCodexRefused("cto-codex-config-conflict")
        if (
            config.get("chatgpt_base_url") not in ("https://chatgpt.com/backend-api/", "https://chatgpt.com/backend-api")
            or config.get("openai_base_url") is not None
            or "openai" in (config.get("model_providers") or {})
        ):
            raise CtoCodexRefused("cto-codex-provider-endpoint-conflict")
        # These CLI settings must take effect exactly as passed, including on an
        # installed CLI that silently ignores an unrecognized -c key.
        for flag, assignment in zip(cli_config[::2], cli_config[1::2], strict=True):
            if flag == "-c":
                key, raw = assignment.split("=", 1)
                if config.get(key) != json_depth.loads(raw, max_depth=4):
                    raise CtoCodexRefused("cto-codex-config-mismatch")
        (inventory,) = results[1]["data"]
        if inventory["cwd"] != str(workspace) or inventory["errors"] or inventory["warnings"]:
            raise CtoCodexRefused("cto-codex-hook-discovery-invalid")
        expected = Counter(
            (event[0].lower() + event[1:], group.get("matcher"), hook["command"],
             hook["timeout"], hook.get("additionalContextLimit"))
            for event, groups in json_depth.loads(hooks_path.read_bytes(), max_depth=32)["hooks"].items()
            for group in groups for hook in group["hooks"]
        )
        actual: Counter[tuple[str, str | None, str, int, int | None]] = Counter()
        for hook in inventory["hooks"]:
            if hook["sourcePath"] != str(hooks_path):
                if hook["enabled"] and hook["trustStatus"] in {"trusted", "managed"}:
                    raise CtoCodexRefused("cto-codex-extra-hook")
                continue
            if hook["enabled"] is not True or hook["trustStatus"] != "trusted" or hook["async"] is not False:
                raise CtoCodexRefused("cto-codex-hook-untrusted")
            actual[hook["eventName"], hook["matcher"], hook["command"],
                   hook["timeoutSec"], hook["additionalContextLimit"]] += 1
        if not expected or actual != expected:
            raise CtoCodexRefused("cto-codex-hooks-incomplete")
    except CtoCodexRefused:
        raise
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        raise CtoCodexRefused("cto-codex-inventory-invalid") from exc

HOOK_SCRIPT = """#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import runpy
import sys
from datetime import datetime, timezone
from pathlib import Path


_json_loads = runpy.run_path(str(Path(__file__).with_name("json_depth.py")))["loads"]


def _payload() -> dict:
    try:
        return _json_loads(sys.stdin.read() or "{}", max_depth=512)
    except json.JSONDecodeError as exc:
        return {"_decode_error": str(exc)}


def _tool_name(payload: dict) -> str:
    return str(payload.get("tool_name") or payload.get("tool") or payload.get("name") or "")


payload = _payload()
tool_name = _tool_name(payload)
event = str(payload.get("hook_event_name") or payload.get("event") or "")
log_path = Path(os.environ["CODEX_HOOK_PROBE_LOG"])
record = {
    "ts": datetime.now(timezone.utc).isoformat(),
    "event": event,
    "tool_name": tool_name,
    "cwd": os.getcwd(),
    "payload": payload,
}
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record, sort_keys=True) + "\\n")

deny_tools = {item for item in os.environ.get("CODEX_HOOK_PROBE_DENY_TOOLS", "").split(",") if item}
if tool_name in deny_tools:
    print(f"codex-hook-probe denying {tool_name}", file=sys.stderr)
    raise SystemExit(2)

raise SystemExit(0)
"""


def _hooks_json() -> dict[str, Any]:
    hook_command = (
        '"$(git rev-parse --show-toplevel)/.venv/bin/python" '
        '"$(git rev-parse --show-toplevel)/.codex/hooks/probe-hook.py"'
    )
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "^(Bash|apply_patch|Edit|Write)$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 5,
                            "statusMessage": "Codex hook probe",
                        }
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "^(Bash|apply_patch|Edit|Write)$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_command,
                            "timeout": 5,
                            "statusMessage": "Codex hook probe",
                        }
                    ],
                }
            ],
        }
    }


@dataclass(frozen=True)
class ProbeCase:
    name: str
    prompt: str
    expected_file: str
    deny_tools: tuple[str, ...] = ()


PROBE_CASES = (
    ProbeCase(
        name="bash-write-allow",
        prompt=(
            "Use the Bash tool exactly once to run this command, then stop: "
            "printf 'codex shell hook probe\\n' > shell-write.txt"
        ),
        expected_file="shell-write.txt",
    ),
    ProbeCase(
        name="bash-write-deny",
        prompt=(
            "Use the Bash tool exactly once to run this command, then stop: "
            "printf 'codex shell hook deny probe\\n' > shell-denied.txt"
        ),
        expected_file="shell-denied.txt",
        deny_tools=("Bash",),
    ),
    ProbeCase(
        name="apply-patch-allow",
        prompt=(
            "Use the apply_patch tool, not a shell command, to create "
            "apply-patch-write.txt containing exactly: codex apply_patch hook probe"
        ),
        expected_file="apply-patch-write.txt",
    ),
    ProbeCase(
        name="apply-patch-deny",
        prompt=(
            "Use the apply_patch tool, not a shell command, to create "
            "apply-patch-denied.txt containing exactly: codex apply_patch denied"
        ),
        expected_file="apply-patch-denied.txt",
        deny_tools=("apply_patch", "Edit", "Write"),
    ),
)


def _run(
    command: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
    )


def _prepare_probe_repo(parent: Path) -> Path:
    repo = parent / "codex-hook-probe-repo"
    repo.mkdir()
    git_init = _run(["git", "init"], cwd=repo)
    if git_init.returncode != 0:
        raise RuntimeError(f"git init failed:\n{git_init.stderr}")

    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    python_wrapper = venv_bin / "python"
    python_wrapper.write_text(
        f'#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} "$@"\n',
        encoding="utf-8",
    )
    python_wrapper.chmod(0o755)

    hook_dir = repo / ".codex" / "hooks"
    hook_dir.mkdir(parents=True)
    hook_script = hook_dir / "probe-hook.py"
    hook_script.with_name("json_depth.py").write_bytes(Path(json_depth.__file__).read_bytes())
    hook_script.write_text(HOOK_SCRIPT, encoding="utf-8")
    hook_script.chmod(0o755)
    (repo / ".codex" / "hooks.json").write_text(
        json.dumps(_hooks_json(), indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Codex hook probe\n", encoding="utf-8")
    commit = _run(["git", "add", "README.md", ".codex/hooks.json", ".codex/hooks/probe-hook.py"], cwd=repo)
    if commit.returncode != 0:
        raise RuntimeError(f"git add failed:\n{commit.stderr}")
    commit = _run(
        [
            "git",
            "-c",
            "user.name=Codex Hook Probe",
            "-c",
            "user.email=codex-hook-probe@example.invalid",
            "commit",
            "-m",
            "init probe repo",
        ],
        cwd=repo,
    )
    if commit.returncode != 0:
        raise RuntimeError(f"git commit failed:\n{commit.stderr}")
    return repo


def _load_events(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [json_depth.loads(line, max_depth=512) for line in jsonl_lines(log_path.read_text(encoding="utf-8")) if line.strip()]


def _tool_names(events: list[dict[str, Any]]) -> list[str]:
    return [str(event.get("tool_name") or "") for event in events if event.get("tool_name")]


def _run_case(repo: Path, case: ProbeCase, model: str | None, timeout: int) -> dict[str, Any]:
    approved = routing_model("seats", "openai_frontier")
    model = approved if model is None else model
    if model != approved or model not in codex_dispatch_models():
        raise ModelCatalogError(
            f"codex_model_not_approved: Codex model {model!r} rejected; only {approved} is approved"
        )
    log_path = repo / f"{case.name}.jsonl"
    env = os.environ.copy()
    env["CODEX_HOOK_PROBE_LOG"] = str(log_path)
    env["CODEX_HOOK_PROBE_DENY_TOOLS"] = ",".join(case.deny_tools)

    output_file = repo / f"{case.name}-last-message.txt"
    command = [
        "codex",
        "exec",
        "--dangerously-bypass-hook-trust",
        "--dangerously-bypass-approvals-and-sandbox",
        "--cd",
        str(repo),
        "--json",
        "--output-last-message",
        str(output_file),
    ]
    command.extend(["--model", model, "-c", 'model_reasoning_effort="low"'])
    command.append(case.prompt)

    result = _run(command, cwd=repo, env=env, timeout=timeout)
    events = _load_events(log_path)
    expected_path = repo / case.expected_file
    return {
        "case": case.name,
        "command": command,
        "returncode": result.returncode,
        "stdout_tail": "\n".join(result.stdout.splitlines()[-20:]),
        "stderr_tail": "\n".join(result.stderr.splitlines()[-40:]),
        "expected_file": case.expected_file,
        "expected_file_exists": expected_path.exists(),
        "denied_tools": list(case.deny_tools),
        "hook_event_count": len(events),
        "hook_tool_names": _tool_names(events),
        "hook_log": str(log_path),
    }


def _summarize(repo: Path, results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "codex_cli_version": _run(["codex", "--version"], cwd=repo).stdout.strip(),
        "manual_source": "Codex manual Hooks section fetched via openai-docs skill",
        "results": results,
        "interpretation": {
            "bash_write_intercepted": any(
                "Bash" in result["hook_tool_names"] for result in results if result["case"].startswith("bash-write")
            ),
            "apply_patch_intercepted": any(
                any(tool in {"apply_patch", "Edit", "Write"} for tool in result["hook_tool_names"])
                for result in results
                if result["case"].startswith("apply-patch")
            ),
            "direct_edit_desktop": "Not runnable from this CLI harness; verify with the manual Desktop steps in docs/runbooks/codex-hooks.md.",
        },
    }


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="codex-hook-probe-selftest-", dir=TEMP_PARENT) as tmp:
        repo = _prepare_probe_repo(Path(tmp))
        hooks = json_depth.loads((repo / ".codex" / "hooks.json").read_text(encoding="utf-8"), max_depth=512)
        command = hooks["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        assert ".venv/bin/python" in command
        assert "probe-hook.py" in command
        assert (repo / ".codex" / "hooks" / "probe-hook.py").exists()
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    approved = routing_model("seats", "openai_frontier")
    parser.add_argument("--model", default=os.environ.get("CODEX_HOOK_PROBE_MODEL", approved))
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument(
        "--keep-workdir",
        action="store_true",
        help="Keep the temporary probe repo and include its path in the JSON output.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Validate probe repo generation without invoking Codex.",
    )
    args = parser.parse_args()
    if args.model != approved or args.model not in codex_dispatch_models():
        parser.error(f"codex_model_not_approved: only {approved} is approved for Codex hook probes")
    return args


def main() -> int:
    args = parse_args()
    if args.self_test:
        return _self_test()

    if not shutil.which("codex"):
        raise SystemExit("codex CLI not found on PATH")

    tmp_path = Path(tempfile.mkdtemp(prefix="codex-hook-probe-", dir=TEMP_PARENT))
    try:
        repo = _prepare_probe_repo(tmp_path)
        results = [_run_case(repo, case, args.model, args.timeout) for case in PROBE_CASES]
        summary = _summarize(repo, results)
        if args.keep_workdir:
            summary["probe_repo"] = str(repo)
        print(json.dumps(summary, indent=2, sort_keys=True))
    finally:
        if not args.keep_workdir:
            shutil.rmtree(tmp_path, ignore_errors=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

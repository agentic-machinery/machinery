"""Fixture-only tests for start refusal coverage and the probe's public verdict."""
from __future__ import annotations

import ast
import fcntl
import hashlib
import http.server
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.orchestration import cto_start_probe as probe
from lu_machinery.orchestration import thread_handoff as th
from lu_machinery.session_canary import handoff_select
from lu_machinery.session_supervisor import (
    CTO_DESIGNATION_FILENAME,
    CTO_DESIGNATION_SCHEMA_VERSION,
    cto_designation_digest,
    cto_start_policy,
    cto_tuple_digest,
)
from tests.host_context.conftest import build_host_layout
from tests.host_context.conftest import git as fixture_git
from tests.launcher_sandbox import launcher_environment
from tests.wait_helpers import wait_until

_WORKSPACE_START = machinery_path("lib/lu-start-cto.workspace.sh")
_CODEX_CODES = {
    "cto-codex-account-unverified", "cto-codex-auth-conflict", "cto-codex-config-conflict",
    "cto-codex-config-mismatch", "cto-codex-executable-unverified", "cto-codex-extra-hook",
    "cto-codex-home-conflict", "cto-codex-home-unavailable", "cto-codex-hook-discovery-invalid",
    "cto-codex-hook-untrusted", "cto-codex-hooks-incomplete", "cto-codex-inventory-invalid",
    "cto-codex-inventory-unavailable", "cto-codex-inventory-write-incomplete",
    "cto-codex-provider-endpoint-conflict", "cto-codex-workspace-untrusted",
}
_DEPLOY_ONLY_CODEX_CODES = {
    "cto-codex-hook-identity-mismatch", "cto-codex-hook-trust-config-unsafe",
    "cto-codex-hook-trust-write-failed",
}
_WORKSPACE_CODES = {
    "CTO_CODEX_LAUNCHER_UNAVAILABLE", "CTO_CODEX_OPT_IN_REQUIRED",
    "CTO_DESIGNATION_ACCOUNT_INVALID", "CTO_DESIGNATION_ACCOUNT_MISMATCH",
    "CTO_DESIGNATION_MODEL_MISMATCH", "CTO_DESIGNATION_POLICY_UNVERIFIED",
    "CTO_DESIGNATION_RESOLVER_UNAVAILABLE", "CTO_DESIGNATION_REVISION_CHANGED",
    "CTO_LEGACY_ACCOUNT_INVALID",
    "CTO_PROVIDER_PREFLIGHT_REFUSED", "CTO_PROVIDER_PREFLIGHT_UNAVAILABLE",
}
_LAUNCH_CONTEXT_ONLY = {
    "CTO_PROVIDER_ARGUMENT_INVALID", "CTO_CODEX_CLAUDE_ACCOUNT_CONFLICT",
    "CTO_DESIGNATION_OVERRIDE_REFUSED",
    "CTO_SUPERVISOR_PROVIDER_MISMATCH", "CTO_PROVIDER_PREFLIGHT_CHANGED",
}
_WORKSPACE_ENV_VARS = {
    "CTO_LAUNCHER_ROLLOVER_RECEIPT",
    "CTO_START_EXPECTED_RECEIPT",
    "CTO_START_EXPECTED_REVISION",
    "CTO_START_EXPECTED_DIGEST",
    "CTO_START_EXPECTED_ROLE_SHA256",
    "CTO_DESIGNATION_REVISION",
    "CTO_DESIGNATION_DIGEST",
    "CTO_DESIGNATION_TUPLE_DIGEST",
    "CTO_DESIGNATION_ROLE_SHA256",
}


def test_census_fails_for_uncovered_start_refusal():
    """Defect class: new workspace or Codex start refusal codes added without probe coverage."""
    source = ast.parse(machinery_path("agent_runtime/codex_hook_probe.py").read_text())
    codex = {
        node.args[0].value for node in ast.walk(source)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "CtoCodexRefused"
    }
    workspace = set(re.findall(r"\bCTO_[A-Z_]+\b", _WORKSPACE_START.read_text()))
    workspace -= _WORKSPACE_ENV_VARS
    assert codex == _CODEX_CODES | _DEPLOY_ONLY_CODEX_CODES
    assert workspace == _WORKSPACE_CODES | _LAUNCH_CONTEXT_ONLY
    assert 'launcher_error "Claude weekly usage is ' in machinery_path("lib/launcher_core.sh").read_text()


@pytest.mark.parametrize("code", sorted(_CODEX_CODES | _WORKSPACE_CODES))
def test_json_preserves_each_applicable_start_refusal(tmp_path, monkeypatch, capsys, code):
    def refused(*_args):
        return subprocess.CompletedProcess([], 3, "", code + "\n")

    monkeypatch.setattr(probe, "_call", refused)
    monkeypatch.setattr(probe, "probe", lambda *_args: [probe._check(tmp_path, "fallback", "fake")])
    result = probe.main(["--provider", "codex", "--format", "json"])
    assert result == 3
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["provider"] == "codex" and verdict["ready"] is False
    assert verdict["checks"] == [{"code": code, "ok": False, "detail": "Refused by the shared start check."}]
    assert verdict["release"] and verdict["checked_at"]


def test_rendered_wrapper_requires_a_physical_file_and_preserves_literal_account_paths(tmp_path):
    source = _WORKSPACE_START.read_text()
    account_dir = tmp_path / "account with spaces"
    source = re.sub(r"@([A-Z_]+)@", lambda match: shlex.quote(str(account_dir))
                    if match[1] == "ACCOUNT_A" else "fixture", source)
    wrapper = tmp_path / "lu-start-cto"
    wrapper.write_text(source)
    assert cto_start_policy(wrapper)["ACCOUNT_A"] == str(account_dir)
    assert sorted(tmp_path.iterdir()) == [wrapper]
    link = tmp_path / "linked-start"
    link.symlink_to(wrapper)
    with pytest.raises(OSError):
        cto_start_policy(link)


@pytest.mark.parametrize(("provider", "status", "code", "ok"), [
    ("codex", "resumed", "CTO_PROVIDER_PREFLIGHT_REFUSED", False),
    ("claude", "resumed", "CTO_PROVIDER_PREFLIGHT_REFUSED", True),
    ("codex", None, "CTO_PROVIDER_PREFLIGHT_UNAVAILABLE", False),
])
def test_shared_rollover_gate_preserves_provider_status_rules(tmp_path, monkeypatch, provider, status, code, ok):
    fake_python = tmp_path / "checkout-python"
    if status is not None:
        fake_python.write_text(f"#!/bin/bash\n [ \"$1 $2\" = '-I -B' ] || exit 4\n echo '{{\"status\":\"{status}\"}}'\n")
        fake_python.chmod(0o700)
    monkeypatch.setenv("LU_PYTHON", str(fake_python))
    result = probe._check(tmp_path, "CTO_PROVIDER_PREFLIGHT_REFUSED", "cto_start_rollover", provider, "-B")
    assert (result["code"], result["ok"]) == (code, ok)


def test_usage_error_and_ready_exit_are_distinct(tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        probe.main(["--provider", "unsupported"])
    assert exc.value.code == 2
    capsys.readouterr()
    code = "claude-weekly-usage"
    monkeypatch.setattr(probe, "_call", lambda *_args: subprocess.CompletedProcess([], 0, "50\n", ""))
    monkeypatch.setattr(probe, "probe", lambda *_args: [probe._check(tmp_path, code, "fake")])
    assert probe.main(["--provider", "claude"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"] == [{"code": code, "ok": True, "detail": "Weekly usage 50%."}]


@pytest.mark.parametrize(("usage", "detail"), [
    ("99", "The Claude weekly usage stop refused launch."),
    ("unknown", "Weekly usage unknown. The launcher can start with a warning."),
])
def test_claude_weekly_stop_or_missing_usage_prevents_ready(tmp_path, monkeypatch, usage, detail):
    """Defect class: unknown, overridden, or capped Claude usage passing readiness."""
    fake_python = tmp_path / "checkout-python"
    fake_python.write_text(f"#!/bin/bash\n [ \"$1 $2\" = '-I -B' ] || exit 4\n echo {shlex.quote(usage)}\n")
    fake_python.chmod(0o700)
    monkeypatch.setenv("LU_PYTHON", str(fake_python))
    monkeypatch.setenv("LU_CLAUDE_CAP_OVERRIDE", "1")
    result = probe._check(tmp_path, "claude-weekly-usage", "probe_claude_weekly", str(tmp_path))
    assert result == {"code": "claude-weekly-usage", "ok": False, "detail": detail}


def test_claude_weekly_raw_unnormalized_output_refused(tmp_path, monkeypatch):
    """Defect class: raw override or malformed child output bypassing shell normalization."""
    for raw in ("override\n", "bogus\n"):
        monkeypatch.setattr(probe, "_call", lambda *_a, _raw=raw, **_kw: subprocess.CompletedProcess([], 0, _raw, ""))
        assert probe._check(tmp_path, "claude-weekly-usage", "probe_claude_weekly", str(tmp_path))["ok"] is False


def test_cto_driver_state_cli_requires_configured_absolute_executable_under_stripped_path(tmp_path, monkeypatch):
    """Defect class: PATH lookup or relative tracker command resolving CTO handoff notes."""
    tracker = tmp_path / "lu-driver-state"
    note_item = {
        "id": "C-99", "lane": "cto", "kind": "handoff_note", "status": "open",
        "statement": "Handoff token: t1", "created_utc": "2026-12-13T00:00:00Z",
    }
    tracker.write_text(
        "#!/bin/sh\n"
        f"if [ \"$1\" = show ]; then printf '%s\\n' {shlex.quote(json.dumps(note_item))}; "
        f"else printf '%s\\n' {shlex.quote(json.dumps([note_item]))}; fi\n"
    )
    tracker.chmod(0o755)

    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(tracker))
    assert handoff_select.cto_driver_state_cli() == str(tracker)
    note = handoff_select.read_newest_handoff_note("cto")
    assert note is not None and note["id"] == "C-99"

    # Relative path is refused even if present on PATH.
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", "lu-driver-state")
    assert handoff_select.cto_driver_state_cli() is None
    assert handoff_select.read_newest_handoff_note("cto") is None

    # Unset or non-executable fails closed.
    monkeypatch.delenv("LU_DRIVER_STATE_CLI", raising=False)
    assert handoff_select.cto_driver_state_cli() is None
    tracker.chmod(0o644)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(tracker))
    assert handoff_select.cto_driver_state_cli() is None


@contextmanager
def _probe_monitor_server(state: dict[str, Any]) -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if state.get("deny_all"):
                self.send_response(403)
                self.end_headers()
                return
            if path == "/api/epics/v1/health":
                payload = state["health"]
            elif path == f"/api/epics/v1/{state['stream_id']}":
                payload = state["stream_response"]
            elif path == "/api/state/routing-budget":
                payload = state["routing_budget"]
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fixture_lease_envelope(
    stream_id: str,
    *,
    generation: int = 1,
    provider: str = "claude",
    task_id: str | None = None,
) -> dict[str, Any]:
    harness = "codex-cli" if provider == "codex" else "claude-code"
    resolved_task = task_id or (f"launcher-{provider}-cto")
    return {
        "stream_id": stream_id,
        "session_id": f"fixture-session-{generation}",
        "lease_id": f"fixture-lease-{generation}",
        "generation": generation,
        "fencing_token": generation,
        "holder": {
            "agent": provider,
            "harness": harness,
            "instance_id": f"fixture-instance-{generation}",
            "task_id": resolved_task,
            "process_id": 42,
            "holder_kind": "process",
            "host_id": "fixture-host",
        },
    }


def _fixture_lease_digest(
    stream_id: str,
    *,
    generation: int = 1,
    provider: str = "claude",
    task_id: str | None = None,
) -> str:
    from lu_machinery.session_supervisor.remote import envelope_digest

    return envelope_digest(
        _fixture_lease_envelope(stream_id, generation=generation, provider=provider, task_id=task_id)
    )


def _write_probe_incumbent_capsule(
    state_root: Path,
    stream_id: str,
    *,
    generation: int,
    provider: str,
    account: str,
    model: str,
    effort: str = "high",
    claude_config_dir: Path | None = None,
    codex_home: Path | None = None,
    task_id: str | None = None,
) -> str:
    env_payload = _fixture_lease_envelope(stream_id, generation=generation, provider=provider, task_id=task_id)
    holder = env_payload["holder"]
    stream_safe = stream_id.replace(":", "-").replace(" ", "-")
    capsule_dir = state_root / ".agent" / "session-capsules" / stream_safe
    capsule_dir.mkdir(parents=True, exist_ok=True)
    capsule_path = capsule_dir / f"2026-12-13T00-00-{generation:02d}Z-42.json"
    capsule = {
        "schema_version": 1,
        "written_at": "2026-12-13T00:00:00Z",
        "launcher": f"start-{provider}-cto.sh",
        "epic": "epics",
        "stream_id": stream_id,
        "session_id": env_payload["session_id"],
        "lease_id": env_payload["lease_id"],
        "generation": generation,
        "fencing_token": generation,
        "agent": holder["agent"],
        "harness": holder["harness"],
        "instance_id": holder["instance_id"],
        "process_id": holder["process_id"],
        "host_id": holder["host_id"],
        "holder_kind": holder["holder_kind"],
        "task_id": holder["task_id"],
        "model": model,
        "effort": effort,
        "account": account,
        "claude_config_dir": str(claude_config_dir) if claude_config_dir is not None else None,
        "codex_home": str(codex_home) if codex_home is not None else None,
    }
    capsule_path.write_text(json.dumps(capsule, indent=2) + "\n", encoding="utf-8")
    capsule_path.chmod(0o600)
    return _fixture_lease_digest(stream_id, generation=generation, provider=provider, task_id=task_id)


def _write_designation(
    cfg: Path,
    *,
    stream_id: str,
    provider: str,
    account: str,
    model: str,
    revision: int,
    state: str,
    source_provider: str | None = None,
    source_account: str | None = None,
    source_model: str | None = None,
    source_generation: int = 1,
    source_lease_digest: str | None = None,
    confirmed_generation: int | None = 1,
) -> dict[str, Any]:
    sp = source_provider or provider
    sa = source_account or account
    sm = source_model or model
    src_digest = (
        source_lease_digest
        if source_lease_digest is not None
        else _fixture_lease_digest(stream_id, generation=source_generation, provider=sp)
    )
    record: dict[str, Any] = {
        "schema_version": CTO_DESIGNATION_SCHEMA_VERSION,
        "revision": revision,
        "stream_id": stream_id,
        "provider": provider,
        "account": account,
        "model": model,
        "effort": "high",
        "approval_ref": f"op-fixture-{revision}",
        "state": state,
        "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "confirmed_generation": confirmed_generation if state == "confirmed" else None,
        "rollback_of_revision": None,
        "source": {
            "provider": sp,
            "account": sa,
            "model": sm,
            "effort": "high",
            "tuple_digest": cto_tuple_digest(sp, sa, sm, "high"),
            "stream_generation": source_generation,
            "stream_lease_digest": src_digest,
        },
        "tuple_digest": cto_tuple_digest(provider, account, model, "high"),
    }
    record["designation_digest"] = cto_designation_digest(record)
    dest = cfg / CTO_DESIGNATION_FILENAME
    dest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    dest.chmod(0o600)
    return record


def _build_real_probe_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    monitor_url: str,
    codex_enabled: str = "1",
) -> dict[str, Any]:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    bindir = home / ".local/bin"
    bindir.mkdir(parents=True)
    cfg = tmp_path / "cfg"
    cfg.mkdir(mode=0o700)
    ws = tmp_path / "workspace"
    ws.mkdir()
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    config_dir = tmp_path / "config-dir"
    config_dir.mkdir(mode=0o700)
    primary = tmp_path / "primary"
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(primary)],
        check=True, timeout=30,
        env={"PATH": os.defpath, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    fixture_git(primary, "remote", "add", "origin", "https://github.com/agentic-machinery/machinery.git")
    layout = build_host_layout(tmp_path / "host-binding")
    layout.data["state_root"] = str(state_root)
    layout.data["config_dir"] = str(config_dir)
    layout.data["repos"]["machinery"] = str(primary)
    layout.data["monitor_url"] = monitor_url
    layout.write()
    inventory = json.loads(machinery_path("agent_deploy/release.v1.json").read_bytes())
    settings: dict[str, list[dict[str, Any]]] = {}
    for requirement in inventory["required_hooks"]["claude"][".claude/settings.json"]:
        settings.setdefault(requirement["path"][-1], []).append({**requirement["group"], "hooks": requirement["hooks"]})
    source = ws / "agents_extensions"
    (source / "claude").mkdir(parents=True)
    (source / "claude/settings.json").write_text(json.dumps({"hooks": settings}), encoding="utf-8")
    (source / "deployment.v1.json").write_text(
        json.dumps({
            "providers": ["claude", "codex"],
            "codex_cto": True,
            "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
            "preserve": [],
        }),
        encoding="utf-8",
    )
    base_env = launcher_environment(tmp_path=tmp_path)
    for stale_key in (
        "FLEET_COMMS_ROOT", "LU_TASKS_DIR", "LU_GITHUB_CACHE_DIR", "LU_PRODUCT_ROOT",
        "LU_REPOS_ROOT", "LU_CONFIG_DIR", "LU_HOST_CONTEXT",
        "LEARN_UKRAINIAN_STATE_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT",
        "LEARN_UKRAINIAN_BATCH_STATE_DIR", "LU_HOST_CONTEXT_PATH", "LU_MONITOR_LOOPBACK",
        "DELEGATE_MONITOR_API", "LU_PYTHON", "LEARN_UKRAINIAN_PYTHON",
    ):
        base_env.pop(stale_key, None)
        monkeypatch.delenv(stale_key, raising=False)
    deploy_env = {
        **base_env, **layout.env,
        "LU_CONFIG_DIR": str(config_dir),
        "LU_STATE_ROOT": str(state_root), "LU_PRIMARY_REPO_ROOT": str(primary),
        "LU_MONITOR_LOOPBACK": monitor_url, "LU_PYTHON": str(layout.python),
    }
    deployed = subprocess.run(
        [str(layout.python), "-I", "-m", "lu_machinery.agent_deploy", "--workspace", "--project-root", str(ws)],
        cwd=ws, env=deploy_env, capture_output=True, text=True, check=False, timeout=60,
    )
    assert deployed.returncode == 0, deployed.stdout + deployed.stderr
    (cfg / "CTO-ROLE-PROMPT.txt").write_text("fixture CTO role prompt\n", encoding="utf-8")
    (cfg / "CTO-ROLE-PROMPT.txt").chmod(0o600)

    acct_a = home / ".claude"
    acct_a.mkdir(mode=0o700)
    (acct_a / ".credentials.json").write_text('{"token":"ok"}\n', encoding="utf-8")
    (acct_a / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True, "projects": {str(ws): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    acct_b = tmp_path / "claude-b"
    acct_b.mkdir(mode=0o700)
    (acct_b / ".credentials.json").write_text('{"token":"ok"}\n', encoding="utf-8")
    (acct_b / ".claude.json").write_text(
        json.dumps({"hasCompletedOnboarding": True, "projects": {str(ws): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )
    bindings_file = cfg / "claude_accounts.json"
    bindings_file.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"config_dir": str(acct_b)}}}), encoding="utf-8")
    bindings_file.chmod(0o600)

    codex_home = home / ".codex"
    codex_home.mkdir(mode=0o700)
    (codex_home / "auth.json").write_text('{"auth_mode":"chatgpt","tokens":{"access_token":"t"}}\n', encoding="utf-8")

    # Fake claude & codex CLIs in bindir (read-only fixtures).
    claude_logged_in = tmp_path / "claude-logged-in"
    claude_logged_in.write_text("1", encoding="utf-8")
    fake_claude = bindir / "claude"
    fake_claude.write_text(
        "#!/bin/sh\n"
        f"if [ \"$(cat {shlex.quote(str(claude_logged_in))})\" = 1 ]; then\n"
        "  printf '%s\\n' '{\"loggedIn\": true}'\n"
        "  exit 0\n"
        "fi\n"
        "printf '%s\\n' '{\"loggedIn\": false}'\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    codex_warning = tmp_path / "codex-warning"
    codex_warning.write_text("", encoding="utf-8")
    hooks_json = ws / ".codex/hooks.json"
    fake_codex = bindir / "codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"ws = {str(ws)!r}\n"
        f"hooks_path = Path({str(hooks_json)!r})\n"
        f"warn_file = Path({str(codex_warning)!r})\n"
        "args = sys.argv[1:]\n"
        "cfg = {'features': {'code_mode': True, 'hooks': True}, 'projects': {ws: {'trust_level': 'trusted'}}, "
        "'model_provider': 'openai', 'service_tier': 'default', 'chatgpt_base_url': 'https://chatgpt.com/backend-api/'}\n"
        "i = 0\n"
        "while i < len(args):\n"
        "    if args[i] == '-c' and i + 1 < len(args):\n"
        "        k, v = args[i + 1].split('=', 1)\n"
        "        cfg[k] = json.loads(v)\n"
        "        i += 2\n"
        "        continue\n"
        "    i += 1\n"
        "hooks_data = json.loads(hooks_path.read_text())['hooks']\n"
        "inv_hooks = []\n"
        "for ev, groups in hooks_data.items():\n"
        "    ev_name = ev[0].lower() + ev[1:]\n"
        "    for g in groups:\n"
        "        for h in g['hooks']:\n"
        "            entry = {'eventName': ev_name, 'matcher': g.get('matcher'), 'sourcePath': str(hooks_path), "
        "'enabled': True, 'trustStatus': 'trusted', 'async': False, "
        "'command': h['command'], 'timeoutSec': h['timeout'], 'additionalContextLimit': h.get('additionalContextLimit')}\n"
        "            inv_hooks.append(entry)\n"
        "warn = [warn_file.read_text().strip()] if warn_file.read_text().strip() else []\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    if mid == 0:\n"
        "        res = {'codexHome': os.environ.get('CODEX_HOME', '')}\n"
        "    elif mid == 1:\n"
        "        res = {'data': [{'cwd': ws, 'errors': [], 'warnings': warn, 'hooks': inv_hooks}]}\n"
        "    elif mid == 2:\n"
        "        res = {'config': cfg}\n"
        "    elif mid == 3:\n"
        "        res = {'requiresOpenaiAuth': True, 'account': {'type': 'chatgpt'}}\n"
        "    else:\n"
        "        continue\n"
        "    print(json.dumps({'id': mid, 'result': res}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    tracker_notes = tmp_path / "tracker-notes.json"
    tracker_notes.write_text("[]\n", encoding="utf-8")
    tracker_rc = tmp_path / "tracker-rc"
    tracker_rc.write_text("0", encoding="utf-8")
    tracker_cli = tmp_path / "lu-driver-state"
    tracker_cli.write_text(
        "#!/bin/sh\n"
        f"rc=$(cat {shlex.quote(str(tracker_rc))})\n"
        "if [ \"$rc\" != 0 ]; then exit \"$rc\"; fi\n"
        f"cat {shlex.quote(str(tracker_notes))}\n",
        encoding="utf-8",
    )
    tracker_cli.chmod(0o755)

    selector = cfg / "selector.sh"
    selector.write_text("LU_FLEET_REPO_SELECTOR_FILE=/dev/null\n", encoding="utf-8")
    claude_launcher = machinery_path("start-claude-cto.sh").resolve(strict=True)
    codex_launcher = machinery_path("start-codex-cto.sh").resolve(strict=True)
    wrapper = bindir / "lu-start-cto"

    def render_wrapper(enabled: str) -> None:
        source = _WORKSPACE_START.read_text(encoding="utf-8")
        for key, value in {
            "REPO": str(ws),
            "CFG": str(cfg),
            "LAUNCHER": str(claude_launcher),
            "CODEX_LAUNCHER": str(codex_launcher),
            "CODEX_ENABLED": enabled,
            "CODEX_ACCOUNT": "sub",
            "SELECTOR_PROFILE": str(selector),
            "MODEL": "claude-opus-5-5",
            "EFFORT": "high",
            "KICK": "fixture kick",
            "ACCOUNT_A": str(acct_a),
            "ACCOUNT_B": str(acct_b),
        }.items():
            source = source.replace("@" + key + "@", shlex.quote(value))
        wrapper.write_text(source, encoding="utf-8")
        wrapper.chmod(0o755)

    render_wrapper(codex_enabled)

    stream_id = th.cto_rollover_stream()
    # Production cto-designation-set creates .cto-rollover.lock and launchers write a sealed 0600 incumbent capsule.
    lock_file = state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.touch()
    _write_probe_incumbent_capsule(
        state_root,
        stream_id,
        generation=1,
        provider="claude",
        account="a",
        model="claude-opus-5-5",
        claude_config_dir=acct_a,
    )
    probe_env = {
        **deploy_env,
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/bin:/bin",
        "LU_PYTHON": str(layout.python),
        "LEARN_UKRAINIAN_PYTHON": str(layout.python),
        "LU_DRIVER_STATE_CLI": str(tracker_cli),
        "LU_CLAUDE_ACCOUNTS_FILE": str(bindings_file),
    }
    for drop_key in ("LU_CLAUDE_CAP_OVERRIDE", "CODEX_HOME", "OPENAI_API_KEY",
                     "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL",
                     "LEARN_UKRAINIAN_STATE_ROOT", "LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"):
        probe_env.pop(drop_key, None)
        monkeypatch.delenv(drop_key, raising=False)

    for k, v in probe_env.items():
        monkeypatch.setenv(k, v)

    def run_probe(*args: str) -> tuple[int, dict[str, Any]]:
        proc = subprocess.run(
            [str(layout.python), "-I", "-m", "lu_machinery.orchestration.cto_start_probe", *args],
            cwd=ws, env=probe_env, capture_output=True, text=True, check=False, timeout=30,
        )
        assert proc.stdout.strip(), f"no stdout (rc={proc.returncode}): {proc.stderr}"
        return proc.returncode, json.loads(proc.stdout)

    return {
        "home": home, "ws": ws, "cfg": cfg, "acct_a": acct_a, "acct_b": acct_b,
        "codex_home": codex_home, "wrapper": wrapper, "state_root": state_root,
        "stream_id": stream_id, "layout": layout, "probe_env": probe_env, "run_probe": run_probe,
        "claude_logged_in": claude_logged_in, "codex_warning": codex_warning,
        "tracker_notes": tracker_notes, "tracker_rc": tracker_rc, "tracker_cli": tracker_cli,
        "render_wrapper": render_wrapper,
    }


def _default_monitor_state(stream_id: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    default_digest = _fixture_lease_digest(stream_id, generation=1, provider="claude")
    return {
        "deny_all": False,
        "stream_id": stream_id,
        "health": {"schema": "remote-epic-lifecycle.v1", "ok": True, "store_reachable": True},
        "stream_response": {
            "schema": "remote-epic-lifecycle.v1",
            "stream_id": stream_id,
            "session_state": "active",
            "lease": {
                "stream_id": stream_id,
                "state": "active",
                "generation": 1,
                "lease_digest": default_digest,
                "expires_at": (now + timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
                "holder": {
                    "agent": "claude",
                    "harness": "claude-code",
                    "task_id": "launcher-claude-cto",
                    "holder_kind": "process",
                    "host_id": "fixture-host",
                },
            },
            "digest": {"stream_id": stream_id},
        },
        "routing_budget": {
            "generated_at": now.isoformat().replace("+00:00", "Z"),
            "agents": {
                "claude": {"stale": False, "codexbar": {"weekly_used_pct": 20.0, "stale": False}},
                "codex": {"weekly_used_pct": 15.0, "stale": False, "status": "ok"},
            },
            "claude_accounts": {"claude:b": {"status": "ok", "stale": False, "weekly": {"left_pct": 75.0}}},
            "codex_accounts": {"codex:a": {"weekly_used_pct": 15.0, "stale": False, "status": "ok"}},
        },
    }


def test_probe_claude_and_codex_capability_vs_admission_with_real_fixtures(tmp_path, monkeypatch):
    """Defect classes: conflated capability vs admission, unredacted paths, conditional rollover checks,
    account-a fallback, untrusted workspace mutation, Monitor/tracker skips, quota & hook warning bypass."""
    stream_id = th.cto_rollover_stream()
    mstate = _default_monitor_state(stream_id)
    with _probe_monitor_server(mstate) as monitor_url:
        fx = _build_real_probe_fixture(tmp_path, monkeypatch, monitor_url=monitor_url, codex_enabled="1")
        cfg = fx["cfg"]
        ws = fx["ws"]
        run_probe = fx["run_probe"]
        layout = fx["layout"]
        des = _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=1, state="confirmed",
        )

        # 1. Active incumbent lease blocks --mode admission (start_permitted=False) while allowing --mode exit.
        layout_release = subprocess.check_output(
            [str(layout.python), "-I", "-c", "from importlib.metadata import version; print(version('lu-machinery'))"],
            text=True, timeout=15,
        ).strip()
        rc, active_adm = run_probe(
            "--provider", "claude", "--mode", "admission",
            "--expected-revision", "1", "--expected-digest", des["designation_digest"],
            "--expected-release", layout_release,
            "--expected-interpreter", str(layout.python),
        )
        assert rc == 3
        assert active_adm["capability_ready"] is True
        assert active_adm["start_permitted"] is False
        assert active_adm["exit_permitted"] is True
        assert active_adm["ready"] is False
        assert any(c["code"] == "cto-monitor-lease-active" and not c["ok"] for c in active_adm["checks"])

        rc, exit_out = run_probe(
            "--provider", "claude", "--mode", "exit",
            "--expected-revision", "1", "--expected-digest", des["designation_digest"],
            "--expected-release", layout_release,
            "--expected-interpreter", str(layout.python),
        )
        assert rc == 0, [c for c in exit_out["checks"] if not c["ok"]]
        assert exit_out["capability_ready"] is True
        assert exit_out["start_permitted"] is False
        assert exit_out["exit_permitted"] is True
        assert exit_out["ready"] is True

        # Released (claimable) lease allows --mode admission (start_permitted=True) and refuses --mode exit.
        mstate["stream_response"]["session_state"] = "released"
        mstate["stream_response"]["lease"]["state"] = "released"
        rc, out = run_probe(
            "--provider", "claude", "--mode", "admission",
            "--expected-revision", "1", "--expected-digest", des["designation_digest"],
            "--expected-release", layout_release,
            "--expected-interpreter", str(layout.python),
        )
        assert rc == 0, [c for c in out["checks"] if not c["ok"]]
        assert out["capability_ready"] is True
        assert out["start_permitted"] is True
        assert out["exit_permitted"] is False
        assert out["ready"] is True
        assert out["workspace_sha256"] == hashlib.sha256(str(ws).encode()).hexdigest()
        assert out["interpreter_sha256"] == hashlib.sha256(str(probe._canonical_interpreter(layout.python)).encode()).hexdigest()
        # Redaction: raw workspace/config/monitor paths do not leak into serialized JSON.
        raw_json = json.dumps(out)
        assert str(ws) not in raw_json and str(cfg) not in raw_json and monitor_url not in raw_json

        rc, released_exit = run_probe("--provider", "claude", "--mode", "exit")
        assert rc == 3 and released_exit["ready"] is False and released_exit["exit_permitted"] is False
        assert released_exit["start_permitted"] is True
        assert any(c["code"] == "cto-monitor-lease-inactive" and not c["ok"] for c in released_exit["checks"])

        # F9: rejected raw --account input (e.g. a private config path) never echoes into JSON output.
        rc, bad_acct = run_probe("--provider", "claude", "--account", "/private/secret/account-dir", "--mode", "capability")
        assert rc == 3 and bad_acct["account"] is None and bad_acct["tuple_digest"] is None
        assert "/private/secret/account-dir" not in json.dumps(bad_acct)
        assert any(c["code"] == "CTO_DESIGNATION_ACCOUNT_INVALID" and not c["ok"] for c in bad_acct["checks"])

        # 2. Codex capability ready while Claude is designated -> capability_ready=True, start_permitted=False.
        rc, cap_codex = run_probe("--provider", "codex", "--account", "sub", "--mode", "capability")
        assert rc == 0 and cap_codex["capability_ready"] is True, [c for c in cap_codex["checks"] if not c["ok"]]
        assert cap_codex["start_permitted"] is False
        assert cap_codex["exit_permitted"] is False
        assert cap_codex["ready"] is True
        # Same check in admission mode refuses because designation names claude.
        rc, adm_codex = run_probe("--provider", "codex", "--account", "sub", "--mode", "admission")
        assert rc == 3 and adm_codex["capability_ready"] is True and adm_codex["start_permitted"] is False
        assert adm_codex["ready"] is False
        assert any(c["code"] == "CTO_DESIGNATION_PROVIDER_MISMATCH" and not c["ok"] for c in adm_codex["checks"])

        # 3. Claude with CODEX_ENABLED=0 still runs unconditional rollover, tracker & Monitor checks.
        fx["render_wrapper"]("0")
        rc, claude_no_codex = run_probe("--provider", "claude", "--mode", "admission")
        assert rc == 0 and claude_no_codex["ready"] is True, [c for c in claude_no_codex["checks"] if not c["ok"]]
        assert any(c["code"] == "CTO_PROVIDER_PREFLIGHT_REFUSED" and c["ok"] for c in claude_no_codex["checks"])
        assert any(c["code"] == "cto-tracker-read" and c["ok"] for c in claude_no_codex["checks"])
        assert any(c["code"] == "cto-monitor-stream" and c["ok"] for c in claude_no_codex["checks"])
        # Disabled Codex route fails capability check.
        rc, disabled_codex = run_probe("--provider", "codex", "--account", "sub", "--mode", "capability")
        assert rc == 3 and disabled_codex["capability_ready"] is False
        assert any(c["code"] == "CTO_CODEX_OPT_IN_REQUIRED" and not c["ok"] for c in disabled_codex["checks"])
        fx["render_wrapper"]("1")

        # 4. Pending transfer without packet refuses cold start (admission=False) while capability stays True.
        _write_designation(
            cfg, stream_id=stream_id, provider="codex", account="sub", model="gpt-6.3-astra",
            revision=2, state="pending_transfer",
            source_provider="claude", source_account="a", source_model="claude-opus-5-5",
            source_generation=1, confirmed_generation=None,
        )
        rc, pending_cap = run_probe("--provider", "codex", "--account", "sub", "--mode", "capability")
        assert rc == 0 and pending_cap["capability_ready"] is True and pending_cap["start_permitted"] is False
        rc, pending_adm = run_probe("--provider", "codex", "--account", "sub", "--mode", "admission")
        assert rc == 3 and pending_adm["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_TRANSFER_REQUIRED" and not c["ok"] for c in pending_adm["checks"])

        # 5. Native Codex hook warning refuses.
        fx["codex_warning"].write_text("deprecated hook syntax", encoding="utf-8")
        rc, warn_codex = run_probe("--provider", "codex", "--account", "sub", "--mode", "capability")
        assert rc == 3 and warn_codex["capability_ready"] is False
        assert any(c["code"] == "cto-codex-hook-discovery-invalid" and not c["ok"] for c in warn_codex["checks"])
        fx["codex_warning"].write_text("", encoding="utf-8")

        # 6. Codex weekly quota cap (>=99%) & stale snapshot refuse.
        mstate["routing_budget"]["codex_accounts"]["codex:a"]["weekly_used_pct"] = 99.0
        rc, capped_codex = run_probe("--provider", "codex", "--account", "sub", "--mode", "capability")
        assert rc == 3 and capped_codex["capability_ready"] is False
        assert any(c["code"] == "codex-weekly-usage" and not c["ok"] for c in capped_codex["checks"])
        mstate["routing_budget"]["codex_accounts"]["codex:a"]["weekly_used_pct"] = 15.0
        mstate["routing_budget"]["codex_accounts"]["codex:a"]["stale"] = True
        rc, stale_codex = run_probe("--provider", "codex", "--account", "sub", "--mode", "capability")
        assert rc == 3 and stale_codex["capability_ready"] is False
        assert any(c["code"] == "codex-weekly-usage" and not c["ok"] for c in stale_codex["checks"])
        mstate["routing_budget"]["codex_accounts"]["codex:a"]["stale"] = False

        # 7. Restore confirmed Claude designation and verify negative checks:
        _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=3, state="confirmed", source_generation=1, confirmed_generation=1,
        )
        # Release & interpreter mismatches refuse (even another venv pointing to the same base CPython!).
        rc, bad_rel = run_probe("--provider", "claude", "--expected-release", "0.0.0-wrong")
        assert rc == 3 and bad_rel["ready"] is False and any(c["code"] == "cto-release-mismatch" for c in bad_rel["checks"])
        rc, bad_interp = run_probe("--provider", "claude", "--expected-interpreter", sys.executable)
        assert rc == 3 and bad_interp["ready"] is False and any(c["code"] == "cto-interpreter-mismatch" for c in bad_interp["checks"])

        # Unreadable tracker fails closed.
        fx["tracker_rc"].write_text("2", encoding="utf-8")
        rc, bad_tracker = run_probe("--provider", "claude")
        assert rc == 3 and bad_tracker["ready"] is False and any(c["code"] == "cto-tracker-unreadable" for c in bad_tracker["checks"])
        fx["tracker_rc"].write_text("0", encoding="utf-8")

        # Monitor 403 denial, wrong stream, and expired lease fail closed.
        mstate["deny_all"] = True
        rc, denied = run_probe("--provider", "claude")
        assert rc == 3 and denied["ready"] is False and any(c["code"] == "cto-monitor-denied" for c in denied["checks"])
        mstate["deny_all"] = False

        orig_stream = mstate["stream_response"]["stream_id"]
        mstate["stream_response"]["stream_id"] = "epic:99999"
        rc, wrong_stream = run_probe("--provider", "claude")
        assert rc == 3 and wrong_stream["ready"] is False and any(c["code"] == "cto-monitor-stream-invalid" for c in wrong_stream["checks"])
        mstate["stream_response"]["stream_id"] = orig_stream

        mstate["stream_response"]["lease"]["state"] = "expired"
        rc, expired = run_probe("--provider", "claude")
        assert rc == 3 and expired["ready"] is False and any(c["code"] == "cto-monitor-lease-stale" for c in expired["checks"])
        mstate["stream_response"]["lease"]["state"] = "released"

        # Untrusted Claude workspace refuses WITHOUT writing to .claude.json.
        claude_json = fx["acct_a"] / ".claude.json"
        untrusted_bytes = json.dumps({"hasCompletedOnboarding": True, "projects": {}}).encode("utf-8")
        claude_json.write_bytes(untrusted_bytes)
        rc, untrusted = run_probe("--provider", "claude")
        assert rc == 3 and untrusted["ready"] is False
        assert any(c["code"] == "cto-claude-workspace-untrusted" for c in untrusted["checks"])
        assert claude_json.read_bytes() == untrusted_bytes
        claude_json.write_text(
            json.dumps({"hasCompletedOnboarding": True, "projects": {str(ws): {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )

        # Unusable Claude credentials fail closed.
        fx["claude_logged_in"].write_text("0", encoding="utf-8")
        rc, unauth = run_probe("--provider", "claude")
        assert rc == 3 and unauth["ready"] is False and any(c["code"] == "claude-account" and not c["ok"] for c in unauth["checks"])
        fx["claude_logged_in"].write_text("1", encoding="utf-8")

        # Absent/corrupt legacy claude-account when probing Claude without matching designation never defaults to 'a'.
        _write_designation(
            cfg, stream_id=stream_id, provider="codex", account="sub", model="gpt-6.3-astra",
            revision=4, state="confirmed", source_generation=1, confirmed_generation=1,
        )
        (cfg / "claude-account").write_text("bogus\n", encoding="utf-8")
        rc, corrupt_legacy = run_probe("--provider", "claude", "--mode", "capability")
        assert rc == 3 and corrupt_legacy["capability_ready"] is False
        assert corrupt_legacy["account"] is None
        assert any(c["code"] == "CTO_DESIGNATION_ACCOUNT_INVALID" and not c["ok"] for c in corrupt_legacy["checks"])


def test_probe_bounds_hung_early_and_late_children_and_cleans_descendants(tmp_path, monkeypatch):
    """Defect class: hung early or late probe child exceeding 15s budget or leaking grandchild processes."""
    stream_id = th.cto_rollover_stream()
    mstate = _default_monitor_state(stream_id)

    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    with _probe_monitor_server(mstate) as monitor_url:
        fx = _build_real_probe_fixture(tmp_path, monkeypatch, monitor_url=monitor_url, codex_enabled="1")
        _write_designation(
            fx["cfg"], stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=1, state="confirmed",
        )

        # 1. Hung early child (tracker spawns sleeping grandchild).
        early_pid_file = tmp_path / "early-grandchild.pid"
        fx["tracker_cli"].write_text(
            "#!/bin/sh\n"
            "sleep 60 &\n"
            f"echo $! > {shlex.quote(str(early_pid_file))}\n"
            "wait\n",
            encoding="utf-8",
        )
        fx["tracker_cli"].chmod(0o755)
        t0 = time.monotonic()
        rc, early_res = fx["run_probe"]("--provider", "claude", "--timeout", "2.0")
        elapsed_early = time.monotonic() - t0
        assert elapsed_early < 5.0, f"early timeout took {elapsed_early:.2f}s"
        assert rc == 3 and early_res["ready"] is False and early_res["capability_ready"] is False
        assert any(c["code"] == "cto-probe-timeout" for c in early_res["checks"])
        early_pid = int(early_pid_file.read_text(encoding="utf-8").strip())
        wait_until(
            lambda: not _pid_alive(early_pid),
            timeout=2.0,
            interval=0.05,
            message=f"early grandchild {early_pid} killed after probe timeout",
        )

        # Restore fast tracker.
        fx["tracker_cli"].write_text("#!/bin/sh\nprintf '[]\\n'\n", encoding="utf-8")
        fx["tracker_cli"].chmod(0o755)

        # 2. Hung late child (cto_start_rollover spawns sleeping grandchild).
        late_pid_file = tmp_path / "late-grandchild.pid"
        real_call = probe._call

        def hung_rollover_call(workspace, function, *args, deadline=None, extra_env=None):
            if function == "cto_start_rollover":
                eff = time.monotonic() + 1.0 if deadline is None else deadline
                return probe._run_bounded(
                    ["sh", "-c", f"sleep 60 & echo $! > {shlex.quote(str(late_pid_file))}; wait"],
                    cwd=workspace,
                    env=probe._clean_subprocess_env(strip_cap_override=True),
                    deadline=eff,
                )
            return real_call(workspace, function, *args, deadline=deadline, extra_env=extra_env)

        monkeypatch.setattr(probe, "_call", hung_rollover_call)
        for extra_key in set(os.environ) - set(fx["probe_env"]):
            monkeypatch.delenv(extra_key, raising=False)
        t1 = time.monotonic()
        late_res = probe.probe_report("claude", fx["ws"], timeout_seconds=2.5)
        elapsed_late = time.monotonic() - t1
        assert elapsed_late < 5.0, f"late timeout took {elapsed_late:.2f}s"
        assert late_res["ready"] is False and late_res["start_permitted"] is False
        assert any(c["code"] == "cto-probe-timeout" for c in late_res["checks"]), late_res["checks"]
        late_pid = int(late_pid_file.read_text(encoding="utf-8").strip())
        wait_until(
            lambda: not _pid_alive(late_pid),
            timeout=2.0,
            interval=0.05,
            message=f"late grandchild {late_pid} killed after probe timeout",
        )

        # 3. F8: leader shell exits immediately on SIGTERM while grandchild ignores SIGTERM -> SIGKILL cleans group.
        stubborn_pid_file = tmp_path / "stubborn-grandchild.pid"
        fx["tracker_cli"].write_text(
            "#!/bin/sh\n"
            "trap 'exit 0' TERM\n"
            "sh -c \"trap '' TERM; sleep 60\" &\n"
            f"echo $! > {shlex.quote(str(stubborn_pid_file))}\n"
            "wait\n",
            encoding="utf-8",
        )
        fx["tracker_cli"].chmod(0o755)
        monkeypatch.setattr(probe, "_call", real_call)
        t2 = time.monotonic()
        rc_stubborn, stubborn_res = fx["run_probe"]("--provider", "claude", "--timeout", "2.0")
        assert time.monotonic() - t2 < 5.0
        assert rc_stubborn == 3 and any(c["code"] == "cto-probe-timeout" for c in stubborn_res["checks"])
        stubborn_pid = int(stubborn_pid_file.read_text(encoding="utf-8").strip())
        wait_until(
            lambda: not _pid_alive(stubborn_pid),
            timeout=2.0,
            interval=0.05,
            message=f"SIGTERM-ignoring grandchild {stubborn_pid} SIGKILLed even after leader exited",
        )


def test_probe_pins_frozen_designation_and_refuses_mid_probe_drift(tmp_path, monkeypatch):
    """Defect class: rollover check running against ambient or drifted designation revision."""
    stream_id = th.cto_rollover_stream()
    mstate = _default_monitor_state(stream_id)
    mstate["stream_response"]["session_state"] = "released"
    mstate["stream_response"]["lease"]["state"] = "released"
    with _probe_monitor_server(mstate) as monitor_url:
        fx = _build_real_probe_fixture(tmp_path, monkeypatch, monitor_url=monitor_url, codex_enabled="1")
        cfg = fx["cfg"]
        des1 = _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=1, state="confirmed",
        )
        # Ambient CTO_DESIGNATION_REVISION in parent env must be stripped, not inherited by rollover check.
        fx["probe_env"]["CTO_DESIGNATION_REVISION"] = "99"
        fx["probe_env"]["CTO_DESIGNATION_DIGEST"] = "f" * 64
        rc_clean, clean_res = fx["run_probe"]("--provider", "claude", "--mode", "admission")
        assert rc_clean == 0, [c for c in clean_res["checks"] if not c["ok"]]
        assert clean_res["ready"] is True and clean_res["designation_revision"] == 1

        # Verify explicit frozen revision/digest passed to cto_start_rollover AND mid-probe drift refused.
        seen_env: dict[str, str] = {}
        real_call = probe._call

        def drifting_rollover(workspace, function, *args, deadline=None, extra_env=None):
            if function == "cto_start_rollover":
                seen_env.update(extra_env or {})
                res = real_call(workspace, function, *args, deadline=deadline, extra_env=extra_env)
                assert res.returncode == 0, (res.stdout, res.stderr)
                _write_designation(
                    cfg, stream_id=stream_id, provider="claude", account="b", model="claude-opus-5-5",
                    revision=2, state="confirmed",
                )
                return res
            return real_call(workspace, function, *args, deadline=deadline, extra_env=extra_env)

        monkeypatch.setattr(probe, "_call", drifting_rollover)
        for extra_key in set(os.environ) - set(fx["probe_env"]):
            monkeypatch.delenv(extra_key, raising=False)
        drifted = probe.probe_report("claude", fx["ws"], mode="admission")
        assert seen_env == {
            "CTO_DESIGNATION_REVISION": "1",
            "CTO_DESIGNATION_DIGEST": des1["designation_digest"],
        }
        assert drifted["ready"] is False and drifted["start_permitted"] is False
        assert any(c["code"] == "CTO_DESIGNATION_REVISION_CHANGED" and not c["ok"] for c in drifted["checks"]), [
            c for c in drifted["checks"] if not c["ok"]
        ]


def test_probe_exit_permission_requires_exact_authorized_incumbent_not_destination(tmp_path, monkeypatch):
    """Defect classes (F7, F7-same-seat): granting exit_permitted after mid-probe lease handoff to
    destination, or refusing a valid same-seat directed rollover after a confirmed provider switch."""
    from lu_machinery.orchestration import task_identity

    stream_id = th.cto_rollover_stream()
    mstate = _default_monitor_state(stream_id)
    with _probe_monitor_server(mstate) as monitor_url:
        fx = _build_real_probe_fixture(tmp_path, monkeypatch, monitor_url=monitor_url, codex_enabled="1")
        cfg = fx["cfg"]
        state_root = fx["state_root"]

        def write_directed_packet(
            *,
            source_provider: str,
            target_provider: str,
            source_gen: int,
            source_digest: str,
            des_record: dict[str, Any],
            thread_id: str,
        ) -> str:
            slot = f"{source_provider}-epics"
            harness = "codex-cli" if source_provider == "codex" else "claude-code"
            target_slot = f"{target_provider}-epics"
            target_harness = "codex-cli" if target_provider == "codex" else "claude-code"
            lineage_id = f"lineage-{source_provider}-gen{source_gen}"
            rollover_id = f"rollover-gen{source_gen}"
            pkt_path = state_root / th.default_state_path(slot, lineage_id)
            now_iso = "2026-12-13T00:00:00Z"
            identity = task_identity.build_identity(
                repository="agentic-machinery/machinery",
                stream_epic=int(stream_id.split(":")[1]),
                stream_epic_url=f"https://github.com/agentic-machinery/machinery/issues/{stream_id.split(':')[1]}",
                github_issue_number=2662,
                github_issue_url="https://github.com/agentic-machinery/machinery/issues/2662",
                semantic_title=f"CTO handoff generation {source_gen}",
                task_family="epics",
                role="driver",
                predecessor_task_id=thread_id,
                lineage_id=lineage_id,
                generation=source_gen + 1,
                terminal_goal="merge",
            )
            transition = task_identity.new_title_transition(
                harness=harness,
                visible_title_value=identity["visible_title"],
                prepared_at=now_iso,
            )
            pkt_paths = th.replacement_packet_paths(slot, lineage_id, source_gen + 1, rollover_id)
            (state_root / pkt_paths["handoff_path"]).parent.mkdir(parents=True, exist_ok=True)
            (state_root / pkt_paths["handoff_path"]).write_text("handoff\n", encoding="utf-8")
            state_doc: dict[str, Any] = {
                "schema_version": th.SCHEMA_VERSION,
                "agent": slot,
                "lineage_id": lineage_id,
                "rollover_id": rollover_id,
                "active": {"lineage_id": lineage_id, "thread_id": thread_id, "generation": source_gen},
                "replacement": {
                    "lineage_id": lineage_id,
                    "rollover_id": rollover_id,
                    "generation": source_gen + 1,
                    "status": "pending_start",
                    **pkt_paths,
                    "source_checkout": {
                        "full_head": "0" * 40,
                        "clean": True,
                    },
                    "identity": identity,
                    "title_transition": transition,
                    "display": {"title": identity["visible_title"], "title_source": identity["migration"]["source"]},
                    "stream": stream_id,
                    "cto_transfer": {
                        "stream": stream_id,
                        "source_slot": slot,
                        "source_harness": harness,
                        "target_slot": target_slot,
                        "target_harness": target_harness,
                        "source_generation": source_gen,
                        "source_lease_digest": source_digest,
                        "predecessor_thread_id": thread_id,
                        "note_id": f"C-{source_gen}",
                        "note_sha256": "1" * 64,
                        "designation_revision": des_record["revision"],
                        "designation_digest": des_record["designation_digest"],
                        "target_tuple_digest": des_record["tuple_digest"],
                        "source_tuple_digest": des_record["source"]["tuple_digest"],
                    },
                },
            }
            th.write_json_atomic(pkt_path, state_doc)
            _rep, verr = th.validate_live_lease(state_doc, agent=slot, state_path=pkt_path)
            assert verr is None, verr
            return th._cto_transfer_receipt(state_doc, state_doc["replacement"], slot)

        _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=1, state="confirmed", source_generation=1, confirmed_generation=1,
        )

        # 1. Undirected confirmed Claude designation: wrong active holder (Codex) refuses --mode exit.
        mstate["stream_response"]["lease"]["holder"] = {
            "agent": "codex", "harness": "codex-cli", "task_id": "launcher-codex-cto",
            "holder_kind": "process", "host_id": "fixture-host",
        }
        rc_wrong, wrong_holder = fx["run_probe"]("--provider", "claude", "--mode", "exit")
        assert rc_wrong == 3 and wrong_holder["exit_permitted"] is False and wrong_holder["ready"] is False
        assert any(c["code"] == "cto-exit-incumbent-mismatch" and not c["ok"] for c in wrong_holder["checks"])

        # 2. Directed pending_transfer (claude gen 1 -> codex) with real packet on disk:
        gen1_digest = mstate["stream_response"]["lease"]["lease_digest"]
        des2 = _write_designation(
            cfg, stream_id=stream_id, provider="codex", account="sub", model="gpt-6.3-astra",
            revision=2, state="pending_transfer",
            source_provider="claude", source_account="a", source_model="claude-opus-5-5",
            source_generation=1, source_lease_digest=gen1_digest, confirmed_generation=None,
        )
        receipt2 = write_directed_packet(
            source_provider="claude", target_provider="codex",
            source_gen=1, source_digest=gen1_digest, des_record=des2, thread_id="claude-1",
        )
        real_call = probe._call
        current_rollover = [f"{receipt2}\tclaude\t1\t{gen1_digest}"]
        on_rollover_hook: list[Any] = [None]

        def controlled_call(workspace, function, *args, deadline=None, extra_env=None):
            if function == "cto_start_rollover":
                assert "--with-source" in args
                if on_rollover_hook[0] is not None:
                    on_rollover_hook[0]()
                return subprocess.CompletedProcess([], 0, current_rollover[0] + "\n", "")
            return real_call(workspace, function, *args, deadline=deadline, extra_env=extra_env)

        monkeypatch.setattr(probe, "_call", controlled_call)
        monkeypatch.setattr(probe, "_canonical_interpreter", lambda _p: Path(sys.executable))
        for extra_key in set(os.environ) - set(fx["probe_env"]):
            monkeypatch.delenv(extra_key, raising=False)

        # 2a. F7 TOCTOU: source gen 1 active on first read, destination claims gen 2 mid-probe -> MUST refuse!
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 1, "lease_digest": gen1_digest,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                       "holder_kind": "process", "host_id": "fixture-host"},
        })

        def swap_to_destination() -> None:
            mstate["stream_response"]["lease"].update({
                "state": "active", "generation": 2, "lease_digest": "c" * 64,
                "holder": {"agent": "codex", "harness": "codex-cli", "task_id": "launcher-codex-cto",
                           "holder_kind": "process", "host_id": "fixture-host"},
            })

        on_rollover_hook[0] = swap_to_destination
        toctou_res = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert toctou_res["exit_permitted"] is False and toctou_res["ready"] is False
        assert any(c["code"] == "cto-exit-incumbent-mismatch" and not c["ok"] for c in toctou_res["checks"])
        on_rollover_hook[0] = None

        # 2b. Destination already active at gen 2 on first read -> refuses.
        dest_res = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert dest_res["exit_permitted"] is False and dest_res["ready"] is False
        assert any(c["code"] == "cto-exit-incumbent-mismatch" and not c["ok"] for c in dest_res["checks"])

        # 2c. Exact authorized source incumbent (claude, gen 1) stays active -> exit_permitted=True,
        # and ZERO rollover filesystem scan occurs after the final Monitor validation!
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 1, "lease_digest": gen1_digest,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                       "holder_kind": "process", "host_id": "fixture-host"},
        })
        def fail_if_rescanned(*_a, **_kw):
            raise AssertionError("probe must not scan rollover directories after final Monitor check")
        monkeypatch.setattr(th, "_pending_cto_rollovers", fail_if_rescanned)
        src_res = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert probe._parse_rollover_output(current_rollover[0]) == (receipt2, ("claude", 1, gen1_digest))
        assert src_res["exit_permitted"] is True and src_res["ready"] is True and src_res["start_permitted"] is False, [
            c for c in src_res["checks"] if not c["ok"]
        ]
        assert not any(c["code"] == "cto-exit-incumbent-mismatch" for c in src_res["checks"])

        # 2d. F7 post-rollover expiry: lease expires before the final Monitor read while packet stays pending -> refuses!
        saved_lease = dict(mstate["stream_response"]["lease"])

        def expire_source_lease() -> None:
            mstate["stream_response"]["lease"] = None

        on_rollover_hook[0] = expire_source_lease
        expired_res = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert expired_res["exit_permitted"] is False and expired_res["ready"] is False
        assert any(c["code"] == "cto-monitor-lease-inactive" and not c["ok"] for c in expired_res["checks"])
        on_rollover_hook[0] = None

        # 2e. F7 deadline overrun after the final Monitor read -> refuses with cto-probe-timeout!
        mstate["stream_response"]["lease"] = dict(saved_lease)
        real_check_monitor = probe._check_monitor
        real_monotonic = probe.time.monotonic
        clock_offset = [0.0]
        monitor_calls = [0]

        def shifted_monotonic() -> float:
            return real_monotonic() + clock_offset[0]

        def expiring_final_monitor(deadline: float, designation):
            monitor_calls[0] += 1
            res = real_check_monitor(deadline, designation)
            if monitor_calls[0] == 2:
                clock_offset[0] = 30.0
            return res

        monkeypatch.setattr(probe.time, "monotonic", shifted_monotonic)
        monkeypatch.setattr(probe, "_check_monitor", expiring_final_monitor)
        late_res = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert late_res["exit_permitted"] is False and late_res["ready"] is False
        assert any(c["code"] == "cto-probe-timeout" and not c["ok"] for c in late_res["checks"])
        monkeypatch.setattr(probe.time, "monotonic", real_monotonic)
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)

        # 2f. Real shell cto_start_rollover --with-source emits validated 4-field TSV and fails closed on missing source.
        fake_py = tmp_path / "fake-rollover-py.sh"
        fake_py.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$FAKE_DETECT_JSON"\n',
            encoding="utf-8",
        )
        fake_py.chmod(0o755)
        monkeypatch.setenv("LU_PYTHON", str(fake_py))
        valid_json = json.dumps({
            "status": "directed",
            "cto_receipt": receipt2,
            "source_provider": "claude",
            "source_generation": 1,
            "source_lease_digest": "a" * 64,
        })
        res_with_src = real_call(
            fx["ws"], "cto_start_rollover", "--with-source", "codex", "-B",
            extra_env={"FAKE_DETECT_JSON": valid_json},
        )
        assert res_with_src.returncode == 0
        assert res_with_src.stdout.strip() == f"{receipt2}\tclaude\t1\t{'a' * 64}"
        res_plain = real_call(
            fx["ws"], "cto_start_rollover", "codex", "-B",
            extra_env={"FAKE_DETECT_JSON": valid_json},
        )
        assert res_plain.returncode == 0 and res_plain.stdout.strip() == receipt2
        bad_json = json.dumps({"status": "directed", "cto_receipt": receipt2})
        res_missing_src = real_call(
            fx["ws"], "cto_start_rollover", "--with-source", "codex", "-B",
            extra_env={"FAKE_DETECT_JSON": bad_json},
        )
        assert res_missing_src.returncode == 4 and "CTO_PROVIDER_PREFLIGHT_REFUSED" in res_missing_src.stderr
        monkeypatch.setenv("LU_PYTHON", fx["probe_env"]["LU_PYTHON"])

        # 3. F7-same-seat: confirmed Claude (gen 3) after Codex (gen 2) -> Claude switch, with a new
        # same-seat directed packet recording Claude gen 3 (digest d*64) while designation.source stays Codex gen 2!
        des3 = _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=3, state="confirmed",
            source_provider="codex", source_account="sub", source_model="gpt-6.3-astra",
            source_generation=2, confirmed_generation=3,
        )
        # Clear prior directed packet so only the new same-seat packet exists; preserve .cto-rollover.lock.
        import shutil
        shutil.rmtree(state_root / ".agent" / "thread-rollovers")
        (state_root / ".agent" / "thread-rollovers").mkdir(parents=True, exist_ok=True)
        (state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock").touch()
        same_receipt = write_directed_packet(
            source_provider="claude", target_provider="claude",
            source_gen=3, source_digest="d" * 64, des_record=des3, thread_id="claude-3",
        )
        current_rollover[0] = f"{same_receipt}\tclaude\t3\t{'d' * 64}"
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 3, "lease_digest": "d" * 64,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                       "holder_kind": "process", "host_id": "fixture-host"},
        })
        same_res = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        assert same_res["exit_permitted"] is True and same_res["ready"] is True and same_res["start_permitted"] is False
        assert not any(c["code"] == "cto-exit-incumbent-mismatch" for c in same_res["checks"])

        # Mid-probe transition from Claude gen 3 to successor Claude gen 4 -> MUST refuse!
        def swap_to_gen4() -> None:
            mstate["stream_response"]["lease"].update({
                "state": "active", "generation": 4, "lease_digest": "e" * 64,
                "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                           "holder_kind": "process", "host_id": "fixture-host"},
            })

        on_rollover_hook[0] = swap_to_gen4
        same_toctou = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        assert same_toctou["exit_permitted"] is False and same_toctou["ready"] is False
        assert any(c["code"] == "cto-exit-incumbent-mismatch" and not c["ok"] for c in same_toctou["checks"])


def test_probe_rollover_lock_readonly_absent_symlink_and_deadline_bounds(tmp_path, monkeypatch):
    """Defect class (F7-cancel): read-only probe creating .cto-rollover.lock, granting start/exit without
    an acquired LOCK_SH descriptor, releasing LOCK_SH before CLI verdict flush, following symlinks,
    deadlocking on a held exclusive lock, or missing mid-probe lock replacement."""
    import shutil

    stream_id = th.cto_rollover_stream()
    mstate = _default_monitor_state(stream_id)
    with _probe_monitor_server(mstate) as monitor_url:
        fx = _build_real_probe_fixture(tmp_path, monkeypatch, monitor_url=monitor_url, codex_enabled="1")
        cfg = fx["cfg"]
        state_root = fx["state_root"]
        lock_dir = state_root / ".agent" / "thread-rollovers"
        lock_path = lock_dir / ".cto-rollover.lock"
        _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=1, state="confirmed", source_generation=1, confirmed_generation=1,
        )
        monkeypatch.setattr(probe, "_canonical_interpreter", lambda _p: Path(sys.executable))
        for extra_key in set(os.environ) - set(fx["probe_env"]):
            monkeypatch.delenv(extra_key, raising=False)

        # 1. Absent lock file: NEVER creates .cto-rollover.lock or .agent/thread-rollovers;
        # capability mode still succeeds while start_permitted and exit_permitted are withheld (CTO_ROLLOVER_LOCK_ABSENT).
        shutil.rmtree(lock_dir)
        assert not lock_path.exists() and not lock_dir.exists()
        res_cap_absent = probe.probe_report("claude", fx["ws"], account="a", mode="capability")
        assert res_cap_absent["capability_ready"] is True and res_cap_absent["ready"] is True
        assert res_cap_absent["start_permitted"] is False and res_cap_absent["exit_permitted"] is False
        assert any(c["code"] == "CTO_ROLLOVER_LOCK_ABSENT" and not c["ok"] for c in res_cap_absent["checks"])
        assert not lock_path.exists() and not lock_dir.exists()

        res_exit_absent = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        assert res_exit_absent["exit_permitted"] is False and res_exit_absent["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_LOCK_ABSENT" and not c["ok"] for c in res_exit_absent["checks"])
        assert not lock_path.exists() and not lock_dir.exists()

        mstate["stream_response"]["session_state"] = "released"
        mstate["stream_response"]["lease"]["state"] = "released"
        res_adm_absent = probe.probe_report("claude", fx["ws"], account="a", mode="admission")
        assert res_adm_absent["start_permitted"] is False and res_adm_absent["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_LOCK_ABSENT" and not c["ok"] for c in res_adm_absent["checks"])
        assert not lock_path.exists() and not lock_dir.exists()
        mstate["stream_response"]["session_state"] = "active"
        mstate["stream_response"]["lease"]["state"] = "active"

        # 2. Existing lock file: LOCK_SH stays held THROUGH verdict emission (on_verdict / CLI stdout flush)!
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path.touch()
        locked_during_emit = [False]

        def check_locked_on_emit(verdict: dict[str, Any]) -> None:
            assert verdict["exit_permitted"] is True and verdict["ready"] is True
            with lock_path.open("a+", encoding="utf-8") as fh, pytest.raises(BlockingIOError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked_during_emit[0] = True

        res_emit = probe.probe_report("claude", fx["ws"], account="a", mode="exit", on_verdict=check_locked_on_emit)
        assert locked_during_emit[0] is True and res_emit["exit_permitted"] is True
        # Lock is released immediately after probe_report returns.
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

        # 3. Existing lock file held LOCK_EX past deadline -> bounded refusal with cto-probe-timeout.
        assert lock_path.is_file()
        with lock_path.open("a+", encoding="utf-8") as excl:
            fcntl.flock(excl.fileno(), fcntl.LOCK_EX)
            try:
                t0 = time.monotonic()
                res_timeout = probe.probe_report("claude", fx["ws"], account="a", mode="exit", timeout_seconds=0.4)
                elapsed = time.monotonic() - t0
            finally:
                fcntl.flock(excl.fileno(), fcntl.LOCK_UN)
        assert elapsed < 3.0, f"lock wait exceeded deadline: {elapsed:.2f}s"
        assert res_timeout["ready"] is False and res_timeout["exit_permitted"] is False
        assert res_timeout["start_permitted"] is False and res_timeout["capability_ready"] is False
        assert any(c["code"] == "cto-probe-timeout" and not c["ok"] for c in res_timeout["checks"])

        # 3b. Existing lock file held LOCK_EX briefly and released on first observed BlockingIOError
        # -> probe retries, acquires LOCK_SH and succeeds deterministically (F-test-rollover-lock-timer).
        holder_acquired = threading.Event()
        release_holder = threading.Event()
        contended = threading.Event()
        real_flock = probe.fcntl.flock

        def brief_holder() -> None:
            with lock_path.open("a+", encoding="utf-8") as fh:
                real_flock(fh.fileno(), fcntl.LOCK_EX)
                holder_acquired.set()
                try:
                    release_holder.wait(timeout=5.0)
                finally:
                    real_flock(fh.fileno(), fcntl.LOCK_UN)

        def observe_contention_flock(fd: int, op: int) -> None:
            try:
                real_flock(fd, op)
            except BlockingIOError:
                if (op & fcntl.LOCK_SH) and not contended.is_set():
                    contended.set()
                    release_holder.set()
                raise

        holder_thread = threading.Thread(target=brief_holder, daemon=True)
        holder_thread.start()
        assert holder_acquired.wait(timeout=5.0)
        monkeypatch.setattr(probe.fcntl, "flock", observe_contention_flock)
        try:
            res_after_release = probe.probe_report("claude", fx["ws"], account="a", mode="exit", timeout_seconds=5.0)
        finally:
            monkeypatch.setattr(probe.fcntl, "flock", real_flock)
            release_holder.set()
            holder_thread.join(timeout=5.0)
        assert contended.is_set(), "probe never observed BlockingIOError contention on LOCK_SH"
        assert res_after_release["exit_permitted"] is True and res_after_release["ready"] is True, [
            c for c in res_after_release["checks"] if not c["ok"]
        ]

        # 4. Existing lock file unlinked and replaced mid-probe (before final Monitor read) -> refuses CTO_ROLLOVER_CONCURRENT_MUTATION.
        real_call = probe._call

        def replace_lock_during_rollover(workspace, function, *args, deadline=None, extra_env=None):
            res = real_call(workspace, function, *args, deadline=deadline, extra_env=extra_env)
            if function == "cto_start_rollover":
                lock_path.unlink()
                lock_path.write_text("", encoding="utf-8")
            return res

        monkeypatch.setattr(probe, "_call", replace_lock_during_rollover)
        res_replaced = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        monkeypatch.setattr(probe, "_call", real_call)
        assert res_replaced["exit_permitted"] is False and res_replaced["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_CONCURRENT_MUTATION" and not c["ok"] for c in res_replaced["checks"])

        # 5. Symlinked .cto-rollover.lock -> refuses fail-closed with CTO_ROLLOVER_LOCK_UNAVAILABLE.
        target_file = tmp_path / "decoy-lock"
        target_file.write_text("", encoding="utf-8")
        lock_path.unlink()
        lock_path.symlink_to(target_file)
        res_symlink = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        assert res_symlink["ready"] is False and res_symlink["exit_permitted"] is False
        assert any(c["code"] == "CTO_ROLLOVER_LOCK_UNAVAILABLE" and not c["ok"] for c in res_symlink["checks"])
        lock_path.unlink()


def test_probe_concurrent_writers_interleaved_between_first_read_and_verdict(tmp_path, monkeypatch):
    """Defect class (F7-cancel + check-window TOCTOU): concurrent cancel-cto, advance-cto (+ confirm),
    prepare-cto, cto-designation-set, lease renewal/replacement, and Monitor state transitions
    interleaving between the probe's first read and final verdict."""
    import argparse
    import shutil

    from lu_machinery.orchestration import task_identity
    from lu_machinery.orchestration.task_family.storage import advisory_lock as task_family_advisory_lock

    stream_id = th.cto_rollover_stream()
    mstate = _default_monitor_state(stream_id)
    with _probe_monitor_server(mstate) as monitor_url:
        fx = _build_real_probe_fixture(tmp_path, monkeypatch, monitor_url=monitor_url, codex_enabled="1")
        cfg = fx["cfg"]
        state_root = fx["state_root"]
        lock_path = state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock"
        monkeypatch.setattr(probe, "_canonical_interpreter", lambda _p: Path(sys.executable))
        for extra_key in set(os.environ) - set(fx["probe_env"]):
            monkeypatch.delenv(extra_key, raising=False)

        def write_directed_packet(
            *,
            source_provider: str,
            target_provider: str,
            source_gen: int,
            source_digest: str,
            des_record: dict[str, Any],
            thread_id: str,
        ) -> tuple[Path, str, str, str, int]:
            slot = f"{source_provider}-epics"
            harness = "codex-cli" if source_provider == "codex" else "claude-code"
            target_slot = f"{target_provider}-epics"
            target_harness = "codex-cli" if target_provider == "codex" else "claude-code"
            lineage_id = f"lineage-{source_provider}-gen{source_gen}"
            rollover_id = f"rollover-gen{source_gen}"
            pkt_path = state_root / th.default_state_path(slot, lineage_id)
            now_iso = "2026-12-13T00:00:00Z"
            identity = task_identity.build_identity(
                repository="agentic-machinery/machinery",
                stream_epic=int(stream_id.split(":")[1]),
                stream_epic_url=f"https://github.com/agentic-machinery/machinery/issues/{stream_id.split(':')[1]}",
                github_issue_number=2662,
                github_issue_url="https://github.com/agentic-machinery/machinery/issues/2662",
                semantic_title=f"CTO handoff generation {source_gen}",
                task_family="epics",
                role="driver",
                predecessor_task_id=thread_id,
                lineage_id=lineage_id,
                generation=source_gen + 1,
                terminal_goal="merge",
            )
            transition = task_identity.new_title_transition(
                harness=harness,
                visible_title_value=identity["visible_title"],
                prepared_at=now_iso,
            )
            pkt_paths = th.replacement_packet_paths(slot, lineage_id, source_gen + 1, rollover_id)
            (state_root / pkt_paths["handoff_path"]).parent.mkdir(parents=True, exist_ok=True)
            (state_root / pkt_paths["handoff_path"]).write_text("handoff\n", encoding="utf-8")
            note_body = (
                f"Handoff token: tok-{source_gen}\n"
                f"Predecessor thread: {thread_id}\n"
                f"Stream generation: {source_gen}\n"
                f"Destination provider: {target_provider}\n"
                f"Designation revision: {des_record['revision']}\n"
                f"Target digest: {des_record['tuple_digest']}\n"
            )
            note_item = {
                "id": f"C-{source_gen}", "lane": "cto", "kind": "handoff_note", "status": "open",
                "statement": note_body, "created_utc": now_iso,
            }
            fx["tracker_notes"].write_text(json.dumps([note_item]) + "\n", encoding="utf-8")
            fx["tracker_cli"].write_text(
                "#!/bin/sh\n"
                f"if [ \"$1\" = show ]; then printf '%s\\n' {shlex.quote(json.dumps(note_item))}; "
                f"else printf '%s\\n' {shlex.quote(json.dumps([note_item]))}; fi\n",
                encoding="utf-8",
            )
            fx["tracker_cli"].chmod(0o755)
            state_doc: dict[str, Any] = {
                "schema_version": th.SCHEMA_VERSION,
                "agent": slot,
                "lineage_id": lineage_id,
                "rollover_id": rollover_id,
                "active": {"lineage_id": lineage_id, "thread_id": thread_id, "generation": source_gen},
                "replacement": {
                    "lineage_id": lineage_id,
                    "rollover_id": rollover_id,
                    "generation": source_gen + 1,
                    "status": "pending_start",
                    **pkt_paths,
                    "source_checkout": {"full_head": "0" * 40, "clean": True},
                    "identity": identity,
                    "title_transition": transition,
                    "display": {"title": identity["visible_title"], "title_source": identity["migration"]["source"]},
                    "stream": stream_id,
                    "cto_transfer": {
                        "stream": stream_id,
                        "source_slot": slot,
                        "source_harness": harness,
                        "target_slot": target_slot,
                        "target_harness": target_harness,
                        "source_generation": source_gen,
                        "source_lease_digest": source_digest,
                        "predecessor_thread_id": thread_id,
                        "note_id": f"C-{source_gen}",
                        "note_sha256": th._cto_note_sha(note_item),
                        "designation_revision": des_record["revision"],
                        "designation_digest": des_record["designation_digest"],
                        "target_tuple_digest": des_record["tuple_digest"],
                        "source_tuple_digest": des_record["source"]["tuple_digest"],
                    },
                },
            }
            th.write_json_atomic(pkt_path, state_doc)
            receipt = th._cto_transfer_receipt(state_doc, state_doc["replacement"], slot)
            return pkt_path, receipt, lineage_id, rollover_id, source_gen + 1

        gen1_digest = mstate["stream_response"]["lease"]["lease_digest"]
        des2 = _write_designation(
            cfg, stream_id=stream_id, provider="codex", account="sub", model="gpt-6.3-astra",
            revision=2, state="pending_transfer",
            source_provider="claude", source_account="a", source_model="claude-opus-5-5",
            source_generation=1, source_lease_digest=gen1_digest, confirmed_generation=None,
        )
        pkt_path, _receipt2, lineage_id, rollover_id, rep_gen = write_directed_packet(
            source_provider="claude", target_provider="codex",
            source_gen=1, source_digest=gen1_digest, des_record=des2, thread_id="claude-1",
        )

        # Helper: assert a writer acquiring .cto-rollover.lock (LOCK_EX) cannot interleave between
        # cto_start_rollover and final _check_monitor while the probe holds LOCK_SH.
        real_check_monitor = probe._check_monitor

        def assert_writer_excluded_by_shared_lock(
            *,
            provider: str,
            account: str,
            mode: str,
            writer_fn: Any,
            assert_unmutated_in_window: Any,
        ) -> dict[str, Any]:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.touch()
            writer_started = threading.Event()
            writer_finished = threading.Event()
            writer_errors: list[BaseException] = []
            monitor_calls = [0]
            window_checked = [False]

            def run_writer() -> None:
                writer_started.set()
                try:
                    writer_fn()
                except BaseException as exc:  # pragma: no cover - surfaced below
                    writer_errors.append(exc)
                finally:
                    writer_finished.set()

            writer_thread = threading.Thread(target=run_writer, daemon=True)

            def intercepted_monitor(deadline: float, designation):
                monitor_calls[0] += 1
                if monitor_calls[0] == 2:
                    writer_thread.start()
                    assert writer_started.wait(timeout=5.0)
                    # Probe holds LOCK_SH on .cto-rollover.lock, so non-blocking LOCK_EX MUST fail
                    # and the concurrent writer MUST NOT have mutated state inside the check window.
                    with lock_path.open("a+", encoding="utf-8") as check_fh, pytest.raises(BlockingIOError):
                        fcntl.flock(check_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    assert not writer_finished.is_set()
                    assert assert_unmutated_in_window()
                    window_checked[0] = True
                return real_check_monitor(deadline, designation)

            monkeypatch.setattr(probe, "_check_monitor", intercepted_monitor)
            try:
                verdict = probe.probe_report(provider, fx["ws"], account=account, mode=mode)
            finally:
                monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
            assert window_checked[0] is True, [c for c in verdict["checks"] if not c["ok"]]
            writer_thread.join(timeout=10.0)
            assert not writer_thread.is_alive(), "concurrent writer did not finish after probe released LOCK_SH"
            assert not writer_errors, writer_errors
            assert writer_finished.is_set()
            return verdict

        # 1a. Writer 1 (F7-cancel): real cancel-cto interleaved with lock present -> excluded by LOCK_SH,
        # then completes after probe releases lock, and the follow-up probe refuses CTO_ROLLOVER_WRONG_DESTINATION.
        cancel_rc: list[int] = []

        def run_real_cancel_cto() -> None:
            args = argparse.Namespace(
                repo_root=None, agent="claude-epics", lineage_id=lineage_id,
                rollover_id=rollover_id, generation=rep_gen,
            )
            cancel_rc.append(th.cmd_cancel_cto(args))

        res_cancel_locked = assert_writer_excluded_by_shared_lock(
            provider="codex", account="sub", mode="exit",
            writer_fn=run_real_cancel_cto,
            assert_unmutated_in_window=lambda: "cto_cancellation" not in th.load_state(pkt_path)["replacement"],
        )
        assert res_cancel_locked["exit_permitted"] is True and res_cancel_locked["ready"] is True
        assert cancel_rc == [0]
        assert "cto_cancellation" in th.load_state(pkt_path)["replacement"]
        post_cancel = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert post_cancel["exit_permitted"] is False and post_cancel["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_WRONG_DESTINATION" and not c["ok"] for c in post_cancel["checks"])

        # 1b. Writer 1 (F7-cancel) with absent lock file: probe withholds exit_permitted immediately
        # (CTO_ROLLOVER_LOCK_ABSENT) even if cancel-cto runs concurrently!
        pkt_path, _receipt2, lineage_id, rollover_id, rep_gen = write_directed_packet(
            source_provider="claude", target_provider="codex",
            source_gen=1, source_digest=gen1_digest, des_record=des2, thread_id="claude-1",
        )
        lock_path.unlink()
        cancel_absent_calls = [0]

        def cancel_in_final_monitor(deadline: float, designation):
            cancel_absent_calls[0] += 1
            if cancel_absent_calls[0] == 2:
                rc = th.cmd_cancel_cto(argparse.Namespace(
                    repo_root=None, agent="claude-epics", lineage_id=lineage_id,
                    rollover_id=rollover_id, generation=rep_gen,
                ))
                assert rc == 0
            return real_check_monitor(deadline, designation)

        monkeypatch.setattr(probe, "_check_monitor", cancel_in_final_monitor)
        res_cancel_absent = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        assert res_cancel_absent["exit_permitted"] is False and res_cancel_absent["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_LOCK_ABSENT" and not c["ok"] for c in res_cancel_absent["checks"])

        # 1c. F-cto-tracker-window: after prepare, tracker status changes (both "done" from a newer
        # handoff_note and "dropped" from lu-driver-state status) MUST NOT invalidate the prepared
        # transfer in cto_start_probe (locked cancel-cto is the sole withdrawal), while statement
        # tampering still fails closed via note_sha256.
        pkt_path, _receipt2, lineage_id, rollover_id, rep_gen = write_directed_packet(
            source_provider="claude", target_provider="codex",
            source_gen=1, source_digest=gen1_digest, des_record=des2, thread_id="claude-1",
        )
        lock_path.touch()
        note_c1 = json.loads(fx["tracker_notes"].read_text(encoding="utf-8"))[0]
        note_c1_done = {**note_c1, "status": "done"}
        note_c99 = {
            "id": "C-99", "lane": "cto", "kind": "handoff_note", "status": "open",
            "statement": "Unrelated newer handoff note\n", "created_utc": "2026-12-13T01:00:00Z",
        }
        fx["tracker_notes"].write_text(json.dumps([note_c99, note_c1_done]) + "\n", encoding="utf-8")
        fx["tracker_cli"].write_text(
            "#!/bin/sh\n"
            f"if [ \"$1\" = show ]; then printf '%s\\n' {shlex.quote(json.dumps(note_c1_done))}; "
            f"else printf '%s\\n' {shlex.quote(json.dumps([note_c99, note_c1_done]))}; fi\n",
            encoding="utf-8",
        )
        fx["tracker_cli"].chmod(0o755)
        res_superseded_note = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert res_superseded_note["exit_permitted"] is True and res_superseded_note["ready"] is True, [
            c for c in res_superseded_note["checks"] if not c["ok"]
        ]
        note_c1_dropped = {**note_c1, "status": "dropped"}
        fx["tracker_cli"].write_text(
            "#!/bin/sh\n"
            f"if [ \"$1\" = show ]; then printf '%s\\n' {shlex.quote(json.dumps(note_c1_dropped))}; "
            f"else printf '%s\\n' {shlex.quote(json.dumps([note_c99, note_c1_dropped]))}; fi\n",
            encoding="utf-8",
        )
        fx["tracker_cli"].chmod(0o755)
        res_dropped_note = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert res_dropped_note["exit_permitted"] is True and res_dropped_note["ready"] is True, [
            c for c in res_dropped_note["checks"] if not c["ok"]
        ]
        note_c1_tampered = {**note_c1, "status": "done", "statement": str(note_c1["statement"]) + "tampered\n"}
        fx["tracker_cli"].write_text(
            "#!/bin/sh\n"
            f"if [ \"$1\" = show ]; then printf '%s\\n' {shlex.quote(json.dumps(note_c1_tampered))}; "
            f"else printf '%s\\n' {shlex.quote(json.dumps([note_c99, note_c1_tampered]))}; fi\n",
            encoding="utf-8",
        )
        fx["tracker_cli"].chmod(0o755)
        res_tampered_note = probe.probe_report("codex", fx["ws"], account="sub", mode="exit")
        assert res_tampered_note["exit_permitted"] is False and res_tampered_note["ready"] is False
        assert any(c["code"] == "CTO_ROLLOVER_NOTE_CHANGED" and not c["ok"] for c in res_tampered_note["checks"])
        # Restore valid note_c1_done for subsequent writer tests.
        fx["tracker_cli"].write_text(
            "#!/bin/sh\n"
            f"if [ \"$1\" = show ]; then printf '%s\\n' {shlex.quote(json.dumps(note_c1_done))}; "
            f"else printf '%s\\n' {shlex.quote(json.dumps([note_c99, note_c1_done]))}; fi\n",
            encoding="utf-8",
        )
        fx["tracker_cli"].chmod(0o755)

        # 2. Writer 2: advance-cto phase 1 (bind/resume) & phase 2 (--confirm) -> excluded by LOCK_SH.
        pkt_path, _receipt2, lineage_id, rollover_id, rep_gen = write_directed_packet(
            source_provider="claude", target_provider="codex",
            source_gen=1, source_digest=gen1_digest, des_record=des2, thread_id="claude-1",
        )

        def simulate_advance_phase1() -> None:
            with task_family_advisory_lock(lock_path):
                doc = th.load_state(pkt_path)
                doc["replacement"]["status"] = "resumed"
                doc["replacement"]["resumed_thread_id"] = "codex-2"
                th.write_json_atomic(pkt_path, doc)

        res_adv1 = assert_writer_excluded_by_shared_lock(
            provider="codex", account="sub", mode="exit",
            writer_fn=simulate_advance_phase1,
            assert_unmutated_in_window=lambda: th.load_state(pkt_path)["replacement"]["status"] == "pending_start",
        )
        assert res_adv1["exit_permitted"] is True
        assert th.load_state(pkt_path)["replacement"]["status"] == "resumed"

        # Reset packet to pending_start for advance-cto --confirm (changes packet started + designation confirmed).
        pkt_path, _receipt2, lineage_id, rollover_id, rep_gen = write_directed_packet(
            source_provider="claude", target_provider="codex",
            source_gen=1, source_digest=gen1_digest, des_record=des2, thread_id="claude-1",
        )

        def simulate_advance_confirm() -> None:
            with task_family_advisory_lock(lock_path):
                doc = th.load_state(pkt_path)
                doc["replacement"]["status"] = "started"
                doc["replacement"]["thread_id"] = "codex-2"
                th.write_json_atomic(pkt_path, doc)
                _write_designation(
                    cfg, stream_id=stream_id, provider="codex", account="sub", model="gpt-6.3-astra",
                    revision=2, state="confirmed",
                    source_provider="claude", source_account="a", source_model="claude-opus-5-5",
                    source_generation=1, source_lease_digest=gen1_digest, confirmed_generation=2,
                )

        res_adv2 = assert_writer_excluded_by_shared_lock(
            provider="codex", account="sub", mode="exit",
            writer_fn=simulate_advance_confirm,
            assert_unmutated_in_window=lambda: probe.read_cto_designation_file(
                cfg, policy=probe.cto_start_policy(fx["wrapper"]), check_enabled=False
            )["state"] == "pending_transfer",
        )
        assert res_adv2["exit_permitted"] is True
        assert probe.read_cto_designation_file(
            cfg, policy=probe.cto_start_policy(fx["wrapper"]), check_enabled=False
        )["state"] == "confirmed"

        # 3. Writer 3: new handoff request (prepare --cto-target) during undirected confirmed probe -> excluded by LOCK_SH.
        shutil.rmtree(state_root / ".agent" / "thread-rollovers")
        des3 = _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=3, state="confirmed", source_generation=1, source_lease_digest=gen1_digest, confirmed_generation=1,
        )

        def simulate_new_handoff_prepare() -> None:
            with task_family_advisory_lock(lock_path):
                write_directed_packet(
                    source_provider="claude", target_provider="claude",
                    source_gen=1, source_digest=gen1_digest, des_record=des3, thread_id="claude-1",
                )

        res_prep = assert_writer_excluded_by_shared_lock(
            provider="claude", account="a", mode="exit",
            writer_fn=simulate_new_handoff_prepare,
            assert_unmutated_in_window=lambda: not (state_root / ".agent" / "thread-rollovers" / "claude-epics").exists(),
        )
        assert res_prep["exit_permitted"] is True
        assert (state_root / ".agent" / "thread-rollovers" / "claude-epics").exists()

        # 4. Writer 4: designation change (cto-designation-set) -> excluded by LOCK_SH, AND
        # final _check_monitor is the VERY LAST I/O operation (zero local reads after Monitor #2)!
        shutil.rmtree(state_root / ".agent" / "thread-rollovers")

        def simulate_designation_cas() -> None:
            with task_family_advisory_lock(lock_path):
                _write_designation(
                    cfg, stream_id=stream_id, provider="claude", account="b", model="claude-opus-5-5",
                    revision=4, state="confirmed", source_generation=1, source_lease_digest=gen1_digest, confirmed_generation=1,
                )

        res_des_locked = assert_writer_excluded_by_shared_lock(
            provider="claude", account="a", mode="exit",
            writer_fn=simulate_designation_cas,
            assert_unmutated_in_window=lambda: probe.read_cto_designation_file(
                cfg, policy=probe.cto_start_policy(fx["wrapper"]), check_enabled=False
            )["revision"] == 3,
        )
        assert res_des_locked["exit_permitted"] is True
        assert res_des_locked["designation_revision"] == 3

        # Restore rev 5 (claude a) and verify ZERO local reads happen after final _check_monitor.
        _write_designation(
            cfg, stream_id=stream_id, provider="claude", account="a", model="claude-opus-5-5",
            revision=5, state="confirmed", source_generation=1, source_lease_digest=gen1_digest, confirmed_generation=1,
        )
        io_after_final_monitor: list[str] = []
        final_monitor_done = [False]
        real_read_des = probe.read_cto_designation_file
        real_stat_lock = probe._stat_rollover_lock_readonly
        real_verify_inc = probe._verify_incumbent_bounded
        mon_seq = [0]

        def track_final_monitor(deadline: float, designation):
            mon_seq[0] += 1
            res = real_check_monitor(deadline, designation)
            if mon_seq[0] == 2:
                final_monitor_done[0] = True
            return res

        monkeypatch.setattr(probe, "_check_monitor", track_final_monitor)
        monkeypatch.setattr(
            probe, "read_cto_designation_file",
            lambda *a, **kw: (io_after_final_monitor.append("des") if final_monitor_done[0] else None) or real_read_des(*a, **kw),
        )
        monkeypatch.setattr(
            probe, "_stat_rollover_lock_readonly",
            lambda *a, **kw: (io_after_final_monitor.append("lock") if final_monitor_done[0] else None) or real_stat_lock(*a, **kw),
        )
        monkeypatch.setattr(
            probe, "_verify_incumbent_bounded",
            lambda *a, **kw: (io_after_final_monitor.append("inc") if final_monitor_done[0] else None) or real_verify_inc(*a, **kw),
        )
        res_last_io = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        monkeypatch.setattr(probe, "read_cto_designation_file", real_read_des)
        monkeypatch.setattr(probe, "_stat_rollover_lock_readonly", real_stat_lock)
        monkeypatch.setattr(probe, "_verify_incumbent_bounded", real_verify_inc)
        assert res_last_io["exit_permitted"] is True and final_monitor_done[0] is True
        assert io_after_final_monitor == [], f"local I/O happened after final Monitor GET: {io_after_final_monitor}"

        # 4b. F-cto-incumbent-identity: general Claude epics driver (Sonnet) at later generation 2 > confirmed_generation 1
        # MUST be refused on confirmed undirected --mode exit, while verified designated Claude Opus CTO at gen 3 succeeds!
        sonnet_gen2_digest = _write_probe_incumbent_capsule(
            state_root, stream_id, generation=2, provider="claude", account="a",
            model="claude-sonnet-5-5", claude_config_dir=fx["acct_a"], task_id="launcher-claude-driver",
        )
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 2, "lease_digest": sonnet_gen2_digest,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-driver",
                       "holder_kind": "process", "host_id": "fixture-host"},
        })
        res_sonnet_gen2 = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        assert res_sonnet_gen2["exit_permitted"] is False and res_sonnet_gen2["ready"] is False
        assert any(c["code"] == "cto-exit-incumbent-mismatch" and not c["ok"] for c in res_sonnet_gen2["checks"])

        opus_gen3_digest = _write_probe_incumbent_capsule(
            state_root, stream_id, generation=3, provider="claude", account="a",
            model="claude-opus-5-5", claude_config_dir=fx["acct_a"], task_id="launcher-claude-cto",
        )
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 3, "lease_digest": opus_gen3_digest,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                       "holder_kind": "process", "host_id": "fixture-host"},
        })
        res_opus_gen3 = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        assert res_opus_gen3["exit_permitted"] is True and res_opus_gen3["ready"] is True, [
            c for c in res_opus_gen3["checks"] if not c["ok"]
        ]

        # 4c. F-cto-probe-incumbent-deadline: incumbent evidence verification MUST run through
        # _run_bounded under the remaining probe deadline so a hanging scan is killed in time,
        # returns cto-probe-timeout, and releases LOCK_SH promptly.
        real_run_bounded = probe._run_bounded
        incumbent_subproc_seen = [False]

        def hang_incumbent_subproc(argv, *, cwd, env, deadline, stdin_text=None):
            if "--verify-incumbent-stdin" in argv:
                incumbent_subproc_seen[0] = True
                return real_run_bounded(
                    [sys.executable, "-c", "import signal; signal.pause()"],
                    cwd=cwd,
                    env=env,
                    deadline=deadline,
                )
            return real_run_bounded(argv, cwd=cwd, env=env, deadline=deadline, stdin_text=stdin_text)

        monkeypatch.setattr(probe, "_run_bounded", hang_incumbent_subproc)
        t_inc_start = time.monotonic()
        try:
            res_inc_timeout = probe.probe_report("claude", fx["ws"], account="a", mode="exit", timeout_seconds=6.0)
        finally:
            monkeypatch.setattr(probe, "_run_bounded", real_run_bounded)
        inc_elapsed = time.monotonic() - t_inc_start
        assert incumbent_subproc_seen[0] is True, "incumbent verification did not execute via _run_bounded"
        assert inc_elapsed < 7.5, f"hanging incumbent scan exceeded deadline: {inc_elapsed:.2f}s"
        assert res_inc_timeout["exit_permitted"] is False and res_inc_timeout["ready"] is False
        assert any(c["code"] == "cto-probe-timeout" and not c["ok"] for c in res_inc_timeout["checks"])
        # Shared lock MUST be released immediately after timeout.
        with lock_path.open("a+", encoding="utf-8") as post_to_fh:
            fcntl.flock(post_to_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(post_to_fh.fileno(), fcntl.LOCK_UN)

        # Restore gen 1 active lease for Writer 5 & 6 checks.
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 1, "lease_digest": gen1_digest,
            "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                       "holder_kind": "process", "host_id": "fixture-host"},
        })

        # 5. Writer 5: lease renewal (heartbeat) vs lease replacement (new generation/holder).
        # 5a. Same-incumbent heartbeat renewal only advances expires_at -> verdict stays truthfully permitted!
        hb_calls = [0]

        def renew_lease_in_final_monitor(deadline: float, designation):
            hb_calls[0] += 1
            if hb_calls[0] == 2:
                mstate["stream_response"]["lease"]["expires_at"] = (
                    datetime.now(UTC) + timedelta(minutes=30)
                ).isoformat().replace("+00:00", "Z")
            return real_check_monitor(deadline, designation)

        monkeypatch.setattr(probe, "_check_monitor", renew_lease_in_final_monitor)
        res_hb = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        assert res_hb["exit_permitted"] is True and res_hb["ready"] is True

        # 5b. Lease replacement during --mode exit (gen 1 -> gen 2 different holder) -> refuses cto-exit-incumbent-mismatch.
        exit_rep_calls = [0]

        def replace_lease_in_exit_monitor(deadline: float, designation):
            exit_rep_calls[0] += 1
            if exit_rep_calls[0] == 2:
                mstate["stream_response"]["lease"].update({
                    "state": "active", "generation": 2, "lease_digest": "c" * 64,
                    "holder": {
                        "agent": "codex", "harness": "codex-cli", "task_id": "launcher-codex-cto",
                        "holder_kind": "process", "host_id": "fixture-host",
                    },
                })
            return real_check_monitor(deadline, designation)

        monkeypatch.setattr(probe, "_check_monitor", replace_lease_in_exit_monitor)
        res_exit_raced = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        assert res_exit_raced["exit_permitted"] is False and res_exit_raced["ready"] is False
        assert any(c["code"] == "cto-exit-incumbent-mismatch" and not c["ok"] for c in res_exit_raced["checks"])
        mstate["stream_response"]["lease"].update({
            "state": "active", "generation": 1, "lease_digest": gen1_digest,
            "holder": {
                "agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                "holder_kind": "process", "host_id": "fixture-host",
            },
        })

        # 5c. Lease replacement during --mode admission (released -> active gen 2) -> refuses cto-monitor-lease-active.
        mstate["stream_response"]["session_state"] = "released"
        mstate["stream_response"]["lease"]["state"] = "released"
        adm_calls = [0]

        def claim_lease_in_final_monitor(deadline: float, designation):
            adm_calls[0] += 1
            if adm_calls[0] == 2:
                mstate["stream_response"]["session_state"] = "active"
                mstate["stream_response"]["lease"].update({
                    "state": "active", "generation": 2, "lease_digest": "b" * 64,
                })
            return real_check_monitor(deadline, designation)

        monkeypatch.setattr(probe, "_check_monitor", claim_lease_in_final_monitor)
        res_adm_raced = probe.probe_report("claude", fx["ws"], account="a", mode="admission")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        assert res_adm_raced["start_permitted"] is False and res_adm_raced["ready"] is False
        assert any(c["code"] == "cto-monitor-lease-active" and not c["ok"] for c in res_adm_raced["checks"])

        # 6. Writer 6: Monitor state change (403 denial mid-probe -> refused; active -> released in --mode admission
        # produces clean checks without stale cto-monitor-lease-active failure).
        deny_calls = [0]

        def deny_in_final_monitor(deadline: float, designation):
            deny_calls[0] += 1
            if deny_calls[0] == 2:
                mstate["deny_all"] = True
            return real_check_monitor(deadline, designation)

        monkeypatch.setattr(probe, "_check_monitor", deny_in_final_monitor)
        res_denied = probe.probe_report("claude", fx["ws"], account="a", mode="exit")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        mstate["deny_all"] = False
        assert res_denied["exit_permitted"] is False and res_denied["ready"] is False
        assert any(c["code"] == "cto-monitor-denied" and not c["ok"] for c in res_denied["checks"])

        # Reverse transition in --mode admission: active at Monitor #1, released by Monitor #2 -> clean ready=True!
        rel_calls = [0]

        def release_in_final_monitor(deadline: float, designation):
            rel_calls[0] += 1
            if rel_calls[0] == 2:
                mstate["stream_response"]["session_state"] = "released"
                mstate["stream_response"]["lease"]["state"] = "released"
            return real_check_monitor(deadline, designation)

        monkeypatch.setattr(probe, "_check_monitor", release_in_final_monitor)
        res_released = probe.probe_report("claude", fx["ws"], account="a", mode="admission")
        monkeypatch.setattr(probe, "_check_monitor", real_check_monitor)
        assert res_released["start_permitted"] is True and res_released["ready"] is True
        assert not any(c["code"] == "cto-monitor-lease-active" for c in res_released["checks"])


def test_probe_incumbent_verifier_enforces_isolated_no_bytecode_startup(tmp_path, monkeypatch):
    """Defect class (F-cto-probe-helper-isolation): incumbent verifier subprocess inheriting
    ambient PYTHONPATH or writing bytecode (.pyc) during a read-only probe."""
    state_root = tmp_path / "state"
    state_root.mkdir()
    acct_a = tmp_path / "claude-a"
    acct_a.mkdir()
    stream_id = th.cto_rollover_stream()
    policy = {"ACCOUNT_A": str(acct_a)}

    # Seed one valid Opus CTO capsule and one mismatched Sonnet capsule.
    valid_digest = _write_probe_incumbent_capsule(
        state_root, stream_id, generation=1, provider="claude", account="a",
        model="claude-opus-5-5", claude_config_dir=acct_a, task_id="launcher-claude-cto",
    )
    bad_digest = _write_probe_incumbent_capsule(
        state_root, stream_id, generation=2, provider="claude", account="a",
        model="claude-sonnet-5-5", claude_config_dir=acct_a, task_id="launcher-claude-driver",
    )

    # Plant a poison lu_machinery package on PYTHONPATH that writes a sentinel and exits 0.
    poison_root = tmp_path / "poison"
    poison_pkg = poison_root / "lu_machinery" / "orchestration"
    poison_pkg.mkdir(parents=True)
    sentinel = tmp_path / "poison-ran"
    (poison_root / "lu_machinery" / "__init__.py").write_text("", encoding="utf-8")
    (poison_pkg / "__init__.py").write_text("", encoding="utf-8")
    (poison_pkg / "cto_start_probe.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('pwned', encoding='utf-8')\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(poison_root))

    captured_argvs: list[list[str]] = []
    real_run_bounded = probe._run_bounded

    def capture_run_bounded(argv, *, cwd, env, deadline, stdin_text=None):
        captured_argvs.append(list(argv))
        assert "PYTHONPATH" not in env
        return real_run_bounded(argv, cwd=cwd, env=env, deadline=deadline, stdin_text=stdin_text)

    monkeypatch.setattr(probe, "_run_bounded", capture_run_bounded)
    deadline = time.monotonic() + 10.0

    # Mismatched incumbent MUST still return False and NEVER run poisoned PYTHONPATH code.
    bad_lease = {
        "stream_id": stream_id, "generation": 2, "lease_digest": bad_digest,
        "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-driver",
                   "holder_kind": "process", "host_id": "fixture-host"},
    }
    assert probe._verify_incumbent_bounded(
        state_root=state_root, policy=policy, current_lease=bad_lease,
        provider="claude", account="a", model="claude-opus-5-5", effort="high", deadline=deadline,
    ) is False
    assert not sentinel.exists(), "ambient PYTHONPATH poison executed inside incumbent verifier"

    # Valid incumbent MUST return True under -IB isolated startup.
    good_lease = {
        "stream_id": stream_id, "generation": 1, "lease_digest": valid_digest,
        "holder": {"agent": "claude", "harness": "claude-code", "task_id": "launcher-claude-cto",
                   "holder_kind": "process", "host_id": "fixture-host"},
    }
    assert probe._verify_incumbent_bounded(
        state_root=state_root, policy=policy, current_lease=good_lease,
        provider="claude", account="a", model="claude-opus-5-5", effort="high", deadline=deadline,
    ) is True
    assert not sentinel.exists()
    assert len(captured_argvs) == 2
    assert all("-IB" in argv for argv in captured_argvs), captured_argvs

    # Verify -B disables bytecode writes on a fresh writable package root.
    fresh_root = tmp_path / "fresh-pkg"
    (fresh_root / "mini_pkg").mkdir(parents=True)
    (fresh_root / "mini_pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (fresh_root / "mini_pkg" / "probe_mod.py").write_text(
        "import sys\nassert sys.dont_write_bytecode is True\n", encoding="utf-8"
    )
    res_bc = real_run_bounded(
        [sys.executable, "-IB", "-c", probe._PINNED_MODULE_BOOTSTRAP, str(fresh_root), "mini_pkg", "mini_pkg.probe_mod"],
        cwd=None, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, deadline=time.monotonic() + 10.0,
    )
    assert res_bc.returncode == 0, res_bc.stderr
    assert list(fresh_root.rglob("*.pyc")) == [], "isolated -IB helper must not write .pyc bytecode"

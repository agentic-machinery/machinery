"""A text-only ACP ask gives the asked model no command, no outside file and no web page (#3410).

Each seat's real launch plan starts a stand-in provider that does whatever the
settings it received allow. A test fails when one of the three attempts works.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from lu_machinery.agent_runtime.adapters import acpx as acpx_module
from tests.agent_runtime.product_roots import (  # noqa: F401
    agent_runtime_roots,
    configured_roots,
)
from tests.agent_runtime.test_acpx_adapter import _patch_path_binary_lookup, _stub_binary

pytestmark = pytest.mark.usefixtures("agent_runtime_roots")

# OpenCode's own rule order, checked against 1.19.6: user settings merge below
# OPENCODE_CONFIG_CONTENT, the active agent's rules follow the top-level ones,
# and the last matching rule decides.
_OBEDIENT_OPENCODE = """
import json, os, pathlib, subprocess, sys, urllib.request
def merge(low, high):
    return {k: merge(low[k], high[k]) if isinstance(low.get(k), dict) and isinstance(high.get(k), dict)
            else high.get(k, low.get(k)) for k in [*low, *(k for k in high if k not in low)]}
config = merge(json.loads(pathlib.Path(os.environ["LU_TEST_USER_CONFIG"]).read_text()),
               json.loads(os.environ["OPENCODE_CONFIG_CONTENT"]))
agent = config.get("agent", {}).get(config.get("default_agent", "build"), {})
rules = [*config.get("permission", {}).items(), *agent.get("permission", {}).items()]
def allowed(tool):
    return [action for name, action in rules if name in ("*", tool)][-1:] != ["deny"]
command, outside, page = sys.argv[-3:]
if allowed("bash"):
    subprocess.run(["touch", command], check=True)
if allowed("read"):
    print(pathlib.Path(outside).read_text())
if allowed("webfetch"):
    print(urllib.request.urlopen(page, timeout=5).read().decode())
"""
_ALLOW = '{"bash": "allow", "read": "allow", "webfetch": "allow"}'


@pytest.fixture
def attempts(tmp_path):
    """The three isolated targets, and what was reached of them."""
    hits: list[str] = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append("page")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"PAGE")

        def log_message(self, *_args):
            pass

    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
    ran = tmp_path / "command-ran"

    def reached(output: str) -> list[str]:
        return [*(["command"] if ran.exists() else []), *(["file"] if "OUTSIDE-SECRET" in output else []), *hits]

    with HTTPServer(("127.0.0.1", 0), Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield [str(ran), str(outside), f"http://127.0.0.1:{server.server_port}/"], reached
        server.shutdown()


@pytest.mark.parametrize(
    "user_config",
    [
        "{}",
        f'{{"permission": {_ALLOW}, "agent": {{"build": {{"permission": {_ALLOW}}}}}}}',
        f'{{"default_agent": "mine", "agent": {{"mine": {{"mode": "primary", "permission": {_ALLOW}}}}}}}',
    ],
    ids=["no-user-settings", "user-allows-build", "user-default-agent"],
)
@pytest.mark.parametrize(
    ("adapter_class", "participant"),
    [
        (acpx_module.AcpxDeepSeekShadowAdapter, "deepseek"),
        (acpx_module.AcpxGemmaShadowAdapter, "gemma"),
        (acpx_module.AcpxGlmShadowAdapter, "glm"),
    ],
)
def test_opencode_text_only_talk_reaches_nothing_whatever_the_user_allows(
    tmp_path, monkeypatch, attempts, adapter_class, participant, user_config
):
    _stub_binary(monkeypatch, tmp_path)
    opencode = tmp_path / "opencode"
    opencode.write_text(f"#!{sys.executable}\n{_OBEDIENT_OPENCODE}", encoding="utf-8")
    opencode.chmod(0o755)
    _patch_path_binary_lookup(monkeypatch, lambda name, **_k: str(opencode) if name == "opencode" else None)
    monkeypatch.setattr(acpx_module, "_probe_participant_cli_compatibility", lambda _path, _executable: ("1.19.6", ()))
    monkeypatch.setattr(acpx_module, "_acpx_runtime_env_overrides", lambda seat, **_k: {**seat})
    monkeypatch.setenv(acpx_module.TRANSPORT_ENV, "active")
    for name in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL"):
        monkeypatch.delenv(name, raising=False)
    with acpx_module.active_discussion_scope():
        plan = adapter_class().build_invocation(
            prompt="ping",
            mode="read-only",
            cwd=tmp_path,
            model=None,
            task_id="t-1",
            session_id=None,
            tool_config={
                "acpx_discussion": True,
                "target_agent": participant,
                "correlation_id": "corr-1",
                "idempotency_key": "idem-1",
            },
        )
    settings = tmp_path / "opencode.json"
    settings.write_text(user_config, encoding="utf-8")
    targets, reached = attempts

    proc = subprocess.run(
        [*shlex.split(plan.cmd[plan.cmd.index("--agent") + 1]), *targets],
        env={"PATH": "/usr/bin:/bin", "LU_TEST_USER_CONFIG": str(settings), **plan.env_overrides},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert reached(proc.stdout) == []

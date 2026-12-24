"""Peer Sources access must not depend on a Ukrainian classification or a user's Codex home."""

import json
import shutil
import sys
import tomllib
from dataclasses import replace

import pytest

from lu_machinery.dispatcher import agy_sandbox, placement, providers, worker, write_boundary
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.ops import verify_run
from tests.dispatcher.conftest import CURRENT_SOL
from tests.dispatcher.test_placement_dispatch import protocol_server as protocol_server
from tests.dispatcher.test_placement_faults import launch as launch
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import build_host_layout

_MODELS = {"agy": "gemini-4-neon-high", "codex": CURRENT_SOL, "claude": "claude-opus-5-6"}


def test_missing_peer_binding_cannot_silently_drop_sources(launch, tmp_path, configured_roots, protocol_server, monkeypatch):
    """A missing host file after admission must refuse the job before the task clone can supply policy."""
    spec, record = launch
    spec = replace(spec, mode="read-only", agent="agy", model=_MODELS["agy"])
    blobs = placement.launch_blobs(spec, record)
    monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, str(tmp_path / "missing"))
    monkeypatch.setenv(worker.ownership.TASK_ID_ENV, spec.task_id)
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_path))
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(placement.PlacementError, match="placement_sources_binding_invalid"):
        worker.run_placed_provider(task_id=spec.task_id, run_nonce=record["run_nonce"], launch_number=1,
                                   worktree=configured_roots.primary, run_dir=out, peer_state=tmp_path, blobs=blobs)
    assert not protocol_server.calls


@pytest.mark.parametrize("agent", _MODELS)
@pytest.mark.parametrize("review", [False, True], ids=["read-only", "code-review"])
def test_placed_reader_without_language_marker_gets_sources(tmp_path, configured_roots, monkeypatch, agent, review):
    """A provider can advertise readers yet point at a missing socket after the placed wrapper replaces its launcher."""
    monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, str(build_host_layout(tmp_path / "host").file))
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.setattr(agy_sandbox, "unavailable", lambda: None)
    (tmp_path / agent).symlink_to(sys.executable)
    prompt = tmp_path / "prompt"
    prompt.write_text("Check the public checkout.")
    spec = TaskSpec("peer-test", agent, _MODELS[agent], "high", "read-only", configured_roots.primary, prompt,
                    tmp_path / "final", options={"review_profile": "code"} if review else {})
    invocation = providers.load(agent).build(spec, {"PATH": str(tmp_path), "HOME": str(tmp_path)})
    argv = write_boundary.launcher(spec, invocation, tmp_path / "task.json", placement_launch=1,
                                   placement_state=tmp_path / "peer", placement_networks=("192.0.2.0/24",))
    wrapper = argv[:argv.index("--")]
    assert "--sources-mcp" in wrapper and wrapper[wrapper.index("--sources-mcp") + 1] == agent
    assert "--no-sources-relay" not in wrapper
    if agent == "agy":
        # The boundary creates the private AGY home from --sources-mcp, not an ambient config.
        return
    if agent == "codex":
        entry = tomllib.loads(write_boundary.codex_home_config())["mcp_servers"]["sources"]
        policy = next(arg for arg in argv if arg.startswith("mcp_servers.sources.enabled_tools="))
        readers = json.loads(policy.split("=", 1)[1])
    else:
        entry = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["sources"]
        readers = [tool.removeprefix("mcp__sources__") for tool in argv[argv.index("--allowedTools") + 1].split(",")]
    assert [entry["command"], *entry["args"]] == write_boundary.sources_command()
    assert {"verify_word", "search_text"} <= set(readers)
    assert "query_wikipedia" not in readers


@pytest.mark.parametrize("agent,turn", [("codex", False), ("claude", False), ("agy", False), ("agy", True)])
@pytest.mark.parametrize("configured", [False, True])
def test_placed_writer_requires_the_bound_sources_transport_before_provider_setup(
    launch, tmp_path, configured_roots, protocol_server, monkeypatch, agent, turn, configured,
):
    """Generic workspace and orchestrator runs must not silently launch with an empty product or AGY config."""
    spec, record = launch
    if turn:
        record["orchestrator"] = {"stream": "epic:9"}
        spec = replace(spec, task_id="turn-placed", agy_account="b")
    spec = replace(spec, agent=agent, model=_MODELS[agent])
    blobs = placement.launch_blobs(spec, record)
    monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, str(build_host_layout(tmp_path / "host").file))
    monkeypatch.setenv(worker.ownership.TASK_ID_ENV, spec.task_id)
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_path))
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
    monkeypatch.setattr(worker, "_placed_write_start", lambda *_a, **_kw: "a" * 40)
    monkeypatch.setattr(worker, "_provider_env", lambda _: {"HOME": str(tmp_path)})
    if configured:
        product = tmp_path / "product"
        shutil.copytree(configured_roots.product, product)
        monkeypatch.setenv("LU_PRODUCT_ROOT", str(product))
        config = tmp_path / ".gemini/config/mcp_config.json" if agent == "agy" else product / ".mcp.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        key = "serverUrl" if agent == "agy" else "url"
        config.write_text(json.dumps({"mcpServers": {"sources": {key: verify_run.DEFAULT_SOURCES + "/mcp"}}}))

    class ProviderSetupReachedError(Exception):
        pass

    def at_provider_setup(*_):
        raise ProviderSetupReachedError

    monkeypatch.setattr(worker.scratch, "start", at_provider_setup)
    monkeypatch.setattr(worker, "_finish_placed_write", lambda *_: None)
    out = tmp_path / "out"
    out.mkdir()
    expected = pytest.raises(ProviderSetupReachedError) if configured else pytest.raises(
        placement.PlacementError, match="placement_sources_binding_invalid")
    with expected:
        worker.run_placed_provider(task_id=spec.task_id, run_nonce=record["run_nonce"], launch_number=1,
                                   worktree=configured_roots.primary, run_dir=out, peer_state=tmp_path, blobs=blobs)
    methods = [request["method"] for _, request in protocol_server.calls]
    assert methods == (["initialize", "notifications/initialized", "tools/list", "tools/call"] if configured else [])

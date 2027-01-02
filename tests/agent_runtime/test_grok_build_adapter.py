"""GrokBuildAdapter tests — native `grok` CLI headless adapter.

These tests don't require the grok binary to be installed — `shutil.which`
is mocked.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.agent_runtime import registry
from lu_machinery.agent_runtime.adapters.base import InvocationPlan
from lu_machinery.agent_runtime.adapters.grok_build import (
    _MCP_REVIEW_DENY_RULES,
    _READ_ONLY_DENY_RULES,
    GROK_BUILD_DEFAULT_EFFORT,
    GROK_BUILD_DEFAULT_MODEL,
    GrokBuildAdapter,
    _translate_mcp_prefix_for_grok_build,
    grok_session_dir,
    resolve_grok_home,
)
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")

FAKE_GROK = "/usr/local/bin/grok"


def _build(prompt: str, tmp_path: Path, **kw):
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        return GrokBuildAdapter().build_invocation(
            prompt=prompt,
            mode=kw.pop("mode", "danger"),
            cwd=tmp_path,
            model=kw.pop("model", None),
            task_id=kw.pop("task_id", None),
            session_id=kw.pop("session_id", None),
            tool_config=kw.pop("tool_config", None),
            effort=kw.pop("effort", None),
        )


def _val(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def _without_guard_agent(cmd: list[str]) -> list[str]:
    """Drop the per-invocation guard agent pair so argv snapshots stay stable."""
    stripped: list[str] = []
    skip_next = False
    for item in cmd:
        if skip_next:
            skip_next = False
            continue
        if item == "--agent":
            skip_next = True
            continue
        stripped.append(item)
    return stripped


def test_basic_headless_invocation(tmp_path):
    plan = _build("Fix the bug in foo.py", tmp_path)
    assert plan.cmd[0] == FAKE_GROK
    assert _val(plan.cmd, "-p") == "Fix the bug in foo.py"
    assert _val(plan.cmd, "--output-format") == "streaming-messages-json"
    assert "--include-partial-messages" not in plan.cmd
    assert "--no-alt-screen" in plan.cmd
    assert _val(plan.cmd, "--cwd") == str(tmp_path)
    assert plan.stdin_payload == ""
    assert plan.output_file is None


def test_json_schema_keeps_json_output_format(tmp_path):
    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}}
    with patch("lu_machinery.agent_runtime.adapters.grok_build.load_output_schema", return_value=schema):
        plan = _build("review", tmp_path)
    try:
        assert _val(plan.cmd, "--output-format") == "json"
        assert json.loads(_val(plan.cmd, "--json-schema")) == schema
        assert "--include-partial-messages" not in plan.cmd
        assert "streaming-messages-json" not in plan.cmd
    finally:
        GrokBuildAdapter().cleanup_invocation(plan)


def test_mode_permission_mapping(tmp_path):
    for mode, perm in [
        ("read-only", "auto"),
        ("workspace-write", "bypassPermissions"),
        ("danger", "bypassPermissions"),
    ]:
        plan = _build("do x", tmp_path, mode=mode)
        assert _val(plan.cmd, "--permission-mode") == perm


def test_read_only_mode_applies_mutation_deny_rules(tmp_path):
    plan = _build("inspect only", tmp_path, mode="read-only")

    assert _val(plan.cmd, "--permission-mode") == "auto"
    assert "--always-approve" not in plan.cmd
    assert _val(plan.cmd, "--disallowed-tools") == "search_replace"
    denied = [plan.cmd[i + 1] for i, item in enumerate(plan.cmd) if item == "--deny"]
    assert denied == list(_READ_ONLY_DENY_RULES)
    assert "Bash" in denied
    assert set(_READ_ONLY_DENY_RULES) == {"Write", "Edit", "Bash"}
    # Fail-closed: no prefix-only Bash rules that leave gh api / tee / sed -i open.
    assert not any(rule.startswith("Bash(") for rule in _READ_ONLY_DENY_RULES)


def test_grok_deny_rules_use_documented_native_permission_prefixes():
    # Pinned to the native Grok CLI headless documentation. These are
    # permission-rule prefixes, not Claude-shaped built-in tool IDs.
    documented_prefixes = {
        "Bash",
        "Edit",
        "Grep",
        "MCPTool",
        "Read",
        "WebFetch",
        "Write",
    }
    assert set(_READ_ONLY_DENY_RULES) <= documented_prefixes
    assert set(_MCP_REVIEW_DENY_RULES) <= documented_prefixes
    assert "Bash" in _READ_ONLY_DENY_RULES
    assert "NotebookEdit" not in _READ_ONLY_DENY_RULES
    assert "NotebookEdit" not in _MCP_REVIEW_DENY_RULES


def test_exact_argv_per_mode(tmp_path):
    # read-only: auto, no always-approve, fail-closed deny on write tools + Bash
    ro_plan = _build("inspect", tmp_path, mode="read-only", model="xai-grok5", effort="high")
    assert ro_plan.cmd == [
        FAKE_GROK,
        "-p",
        "inspect",
        "--output-format",
        "streaming-messages-json",
        "--no-alt-screen",
        "--permission-mode",
        "auto",
        "--cwd",
        str(tmp_path),
        "--deny",
        "Write",
        "--deny",
        "Edit",
        "--deny",
        "Bash",
        "-m",
        "xai-grok5",
        "--effort",
        "high",
        "--disallowed-tools",
        "search_replace",
    ]

    # workspace-write: bypassPermissions, always-approve, no default deny rules,
    # and no --agent (rejected by Grok Build 2.x agent-host).
    ww_plan = _build("edit code", tmp_path, mode="workspace-write", model="xai-grok5", effort="high")
    assert "--agent" not in ww_plan.cmd
    assert ww_plan.cmd == [
        FAKE_GROK,
        "-p",
        "edit code",
        "--output-format",
        "streaming-messages-json",
        "--no-alt-screen",
        "--permission-mode",
        "bypassPermissions",
        "--cwd",
        str(tmp_path),
        "--always-approve",
        "-m",
        "xai-grok5",
        "--effort",
        "high",
    ]

    # danger shares the workspace-write argv (#9008). The equality pin is
    # test_danger_argv_matches_workspace_write.
    danger_plan = _build("danger task", tmp_path, mode="danger", model="xai-grok5", effort="high")
    assert "--agent" not in danger_plan.cmd
    assert danger_plan.cmd == [
        FAKE_GROK,
        "-p",
        "danger task",
        "--output-format",
        "streaming-messages-json",
        "--no-alt-screen",
        "--permission-mode",
        "bypassPermissions",
        "--cwd",
        str(tmp_path),
        "--always-approve",
        "-m",
        "xai-grok5",
        "--effort",
        "high",
    ]


def test_danger_argv_matches_workspace_write(tmp_path):
    """Pin the #9008 decision: danger and workspace-write are one argv without --agent."""
    workspace = _build("edit code", tmp_path, mode="workspace-write", model="xai-grok5", effort="high")
    danger = _build("danger task", tmp_path, mode="danger", model="xai-grok5", effort="high")
    try:
        assert "--agent" not in workspace.cmd
        assert "--agent" not in danger.cmd
        workspace_argv = list(workspace.cmd)
        danger_argv = list(danger.cmd)
        workspace_argv[workspace_argv.index("-p") + 1] = "PROMPT"
        danger_argv[danger_argv.index("-p") + 1] = "PROMPT"
        assert danger_argv == workspace_argv == [
            FAKE_GROK,
            "-p",
            "PROMPT",
            "--output-format",
            "streaming-messages-json",
            "--no-alt-screen",
            "--permission-mode",
            "bypassPermissions",
            "--cwd",
            str(tmp_path),
            "--always-approve",
            "-m",
            "xai-grok5",
            "--effort",
            "high",
        ]
        assert "--deny" not in danger_argv
        assert "--disallowed-tools" not in danger_argv
    finally:
        GrokBuildAdapter().cleanup_invocation(workspace)
        GrokBuildAdapter().cleanup_invocation(danger)


def test_retired_isolation_is_refused(tmp_path):
    with pytest.raises(ValueError, match="trail isolation refused"):
        _build("inspect the sample", tmp_path, mode="read-only", tool_config={"trail_isolation": True})


def test_review_isolation_keeps_its_existing_approval_and_denies(tmp_path):
    review_root = tmp_path / "review"
    for child in ("tmp", "home", "exec"):
        (review_root / child).mkdir(parents=True, exist_ok=True)
    tool_config = {
        "review_isolation": True,
        "review_engine_binary": "/usr/bin/true",
    }
    with patch(
        "lu_machinery.review.isolation.validated_review_write_root",
        return_value=review_root,
    ):
        plan = _build("review evidence", tmp_path, mode="read-only", tool_config=tool_config)

    assert _val(plan.cmd, "--permission-mode") == "bypassPermissions"
    assert "--always-approve" in plan.cmd
    denied = [plan.cmd[index + 1] for index, item in enumerate(plan.cmd) if item == "--deny"]
    assert "Bash" in denied
    assert denied == list(_MCP_REVIEW_DENY_RULES)
    assert _val(plan.cmd, "--disallowed-tools") == "search_replace"


@pytest.mark.parametrize(
    "review_deny_tools",
    ["Bash", ["NotebookEdit"], ["Write", "Bash"], ["Write", "Edit", "Bash", "Glob"]],
)
def test_review_isolation_rejects_unsupported_or_weak_deny_overrides(tmp_path, review_deny_tools):
    review_root = tmp_path / "review"
    for child in ("tmp", "home", "exec"):
        (review_root / child).mkdir(parents=True, exist_ok=True)
    tool_config = {
        "review_isolation": True,
        "review_engine_binary": "/usr/bin/true",
        "review_deny_tools": review_deny_tools,
    }
    with patch("lu_machinery.review.isolation.validated_review_write_root", return_value=review_root):
        with pytest.raises(ValueError, match="review_deny_tools"):
            _build("review evidence", tmp_path, mode="read-only", tool_config=tool_config)


def test_hyphen_leading_prompt_uses_prompt_file(tmp_path):
    plan = _build("--- context: shared\nfix it", tmp_path)
    assert "-p" not in plan.cmd
    pf = Path(_val(plan.cmd, "--prompt-file"))
    assert pf.read_text(encoding="utf-8").startswith("--- context")


def test_tool_config_allow_deny(tmp_path):
    plan = _build("x", tmp_path, tool_config={"allowed_tools": "Read,Grep", "disallowed_tools": "Bash"})
    assert _val(plan.cmd, "--tools") == "Read,Grep"
    assert _val(plan.cmd, "--disallowed-tools") == "Bash"


def test_tool_config_mcp_servers_enables_always_approve(tmp_path):
    plan = _build("x", tmp_path, tool_config={"mcp_server_names": ["sources"]})

    assert "--always-approve" in plan.cmd
    assert "--no-plan" in plan.cmd


def test_mcp_sources_prompt_prefix_translates_to_native_grok_tool_names(tmp_path):
    prompt = "Use mcp__sources__search_style_guide and mcp__sources__verify_words."
    plan = _build(prompt, tmp_path, tool_config={"mcp_server_names": ["sources"]})

    assert "mcp__sources__" not in _val(plan.cmd, "-p")
    assert "sources__search_style_guide" in _val(plan.cmd, "-p")
    assert "sources__verify_words" in _val(plan.cmd, "-p")


def test_translate_mcp_prefix_for_grok_build_is_scoped():
    prompt = "mcp__sources__search_text mcp__rag__legacy"

    assert _translate_mcp_prefix_for_grok_build(prompt) == ("sources__search_text mcp__rag__legacy")


def test_parse_success_json():
    out = json.dumps({"text": "done\n", "stopReason": "end_turn", "sessionId": "abc-123"})
    r = GrokBuildAdapter().parse_response(stdout=out, stderr="", returncode=0, output_file=None)
    assert r.ok
    assert r.response == "done"
    assert r.session_id == "abc-123"
    assert r.rate_limited is False


@pytest.fixture
def recorded_cancelled_turn():
    """Sanitized 2026-10-05 critic-impl-9742-b capture, native CLI 1.0.46.

    batch_state/tasks/critic-impl-9742-b.json recorded rc=0/status=done;
    the native session's updates.jsonl ended with stop_reason=cancelled and
    events.jsonl with turn_ended/outcome=cancelled/permission_cancelled.
    The task's result was 237 UTF-8 bytes of opening narration, with no
    verdict. Keep terminal metadata; replace the private reply and session ID.
    Reconstruct the headless JSON envelope from that recorded terminal update.
    """
    return {
        "text": "[partial opening narration redacted]",
        "stopReason": "cancelled",
        "sessionId": "recorded-session-redacted",
        "modelUsage": {"grok-4.7-build": {"modelCalls": 14}},
    }


@pytest.mark.parametrize("stop_reason", [
    "cancelled", "max_tokens", "tool_use", "error", "EndTurn", "", None, 0, [], {},
])
def test_plain_reply_requires_exact_end_turn(stop_reason):
    from lu_machinery.agent_runtime.failover import classify_failover_trigger

    partial = "Opening narration mentions HTTP 429: too many requests."
    stdout = json.dumps({"text": partial, "stopReason": stop_reason})
    result = GrokBuildAdapter().parse_response(stdout=stdout, stderr="", returncode=0, output_file=None)
    assert not result.ok
    assert result.response == ""
    assert result.failure_code == "provider_stream_incomplete"
    assert partial in result.stderr_excerpt
    assert result.rate_limited is False
    assert classify_failover_trigger(
        parse=result, returncode=0, kill_reason=None, stdout_text=stdout, stderr_text="",
    ) is None


def test_complete_reply_with_log_noise():
    stdout = "startup log\n" + json.dumps({"text": "final report", "stopReason": "end_turn"}) + "\ntrailing log"
    result = GrokBuildAdapter().parse_response(stdout=stdout, stderr="", returncode=0, output_file=None)
    assert result.ok
    assert result.response == "final report"
    assert result.failure_code is None


def test_empty_stdout_with_streamed_text_is_incomplete(recorded_cancelled_turn):
    # Streamed narration in diagnostics cannot substitute for a final envelope.
    result = GrokBuildAdapter().parse_response(
        stdout="", stderr=recorded_cancelled_turn["text"], returncode=0, output_file=None,
    )
    assert not result.ok
    assert result.response == ""
    assert result.failure_code == "provider_stream_incomplete"
    assert recorded_cancelled_turn["text"] in result.stderr_excerpt


@pytest.mark.parametrize("text", ["", " \n"])
def test_end_turn_without_answer_is_not_success(text):
    result = GrokBuildAdapter().parse_response(
        stdout=json.dumps({"text": text, "stopReason": "end_turn"}),
        stderr="", returncode=0, output_file=None,
    )
    assert not result.ok
    assert result.response == ""


def test_parse_failure_nonzero():
    r = GrokBuildAdapter().parse_response(stdout="", stderr="boom", returncode=1, output_file=None)
    assert not r.ok
    assert r.response == ""
    assert r.stderr_excerpt == "boom"


def test_parse_rate_limited():
    r = GrokBuildAdapter().parse_response(
        stdout="", stderr="HTTP 429 too many requests", returncode=1, output_file=None
    )
    assert r.rate_limited is True
    assert not r.ok


def test_parse_plain_fallback():
    r = GrokBuildAdapter().parse_response(stdout="just plain text", stderr="", returncode=0, output_file=None)
    assert not r.ok
    assert r.response == ""
    assert r.failure_code == "provider_stream_incomplete"
    assert "just plain text" in r.stderr_excerpt


def test_registry_native_grok_adapter():
    native = registry.get_agent_entry("grok")
    alias = registry.get_agent_entry("grok-build")
    assert "grok_build:GrokBuildAdapter" in native["adapter"]
    assert "grok_build:GrokBuildAdapter" in alias["adapter"]
    assert native["default_model"] == GROK_BUILD_DEFAULT_MODEL
    assert native["default_effort"] == GROK_BUILD_DEFAULT_EFFORT
    assert "code_writing" in native["capabilities"]
    assert "grok" in registry.available_agents()
    assert "grok-build" in registry.available_agents()


@pytest.mark.parametrize(("model", "refusal"), [
    ("grok-4.5", "unsupported Grok model"), ("grok-4.6", "unsupported Grok model"),
    ("grok-4.7", "unsupported Grok model"), ("grok-4.7-build-fast", "FAST_MODEL_REFUSED"),
    ("xai-grok5[fast=true]", "FAST_MODEL_REFUSED"),
])
def test_grok_build_rejects_retired_or_expensive_pins(tmp_path, model, refusal):
    """Previous ids and every fast variant are not the seat."""
    with pytest.raises(ValueError, match=refusal):
        _build("x", tmp_path, model=model, effort="high")


def _write_2x_session(session_dir: Path, cwd: Path) -> None:
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "meta.json").write_text(
        json.dumps({"schemaVersion": 1, "sessionId": session_dir.name, "workspacePaths": [str(cwd.resolve())]}),
        encoding="utf-8",
    )
    (session_dir / "usage.json").write_text("{}", encoding="utf-8")


def _expected_2x_paths(session_dir: Path) -> tuple[Path, ...]:
    return (
        session_dir,
        session_dir / "usage.json",
        session_dir / "grok-last-active-at",
        session_dir / "session.sqlite",
    )


def test_liveness_signal_paths_returns_tuple(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)
    paths = GrokBuildAdapter().liveness_signal_paths(InvocationPlan(cmd=[], cwd=tmp_path))
    assert isinstance(paths, tuple)
    assert paths == (fake_home / ".grok" / "agent-host" / "sessions",)


def test_liveness_signal_paths_ignore_peer_session_and_shared_home(tmp_path, monkeypatch):
    """Two sessions under the same cwd: only OUR post-snapshot session is a liveness path (#6933)."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    project = tmp_path / "project"
    project.mkdir()
    grok_home = resolve_grok_home()
    peer = grok_session_dir(grok_home, project, "peer-session-aaaa")
    _write_2x_session(peer, project)
    (grok_home / "logs").mkdir(parents=True)
    (grok_home / "logs" / "unified.jsonl").write_text("peer\n", encoding="utf-8")
    (grok_home / "active_sessions.json").write_text("[]\n", encoding="utf-8")

    adapter = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan = adapter.build_invocation(
            prompt="do the work",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )
    assert peer in adapter._session_dir_snapshot
    assert "peer-session-aaaa" in plan.metadata["liveness_session_dir_snapshot"]

    ours = grok_session_dir(grok_home, project, "our-session-bbbb")
    _write_2x_session(ours, project)

    (peer / "usage.json").write_text('{"n":1}\n', encoding="utf-8")
    (grok_home / "logs" / "unified.jsonl").write_text("peer\nmore\n", encoding="utf-8")
    grok_home.touch()

    paths = adapter.liveness_signal_paths(plan)
    sessions_root = grok_home / "agent-host" / "sessions"

    assert grok_home not in paths
    assert (grok_home / "logs" / "unified.jsonl") not in paths
    assert peer not in paths
    assert (peer / "usage.json") not in paths
    assert sessions_root in paths
    assert ours in paths
    assert (ours / "usage.json") in paths
    assert plan.metadata["liveness_session_id"] == "our-session-bbbb"


def test_liveness_signal_paths_resume_binds_exact_session(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    project = tmp_path / "project"
    project.mkdir()
    grok_home = resolve_grok_home()
    peer = grok_session_dir(grok_home, project, "peer-session")
    _write_2x_session(peer, project)
    target = grok_session_dir(grok_home, project, "resume-me")
    _write_2x_session(target, project)

    plan = _build(
        "continue",
        project,
        session_id="resume-me",
        tool_config={"resume": True},
    )
    paths = GrokBuildAdapter().liveness_signal_paths(plan)
    assert paths == _expected_2x_paths(target)
    assert grok_home not in paths
    assert peer not in paths


def test_liveness_newest_post_snapshot_cannot_steal_bound_session(tmp_path, monkeypatch):
    """#6935: pin the first post-snapshot child; a later sibling must not steal."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    project = tmp_path / "project"
    project.mkdir()
    grok_home = resolve_grok_home()

    adapter = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan = adapter.build_invocation(
            prompt="supervised",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )

    ours = grok_session_dir(grok_home, project, "bound-first")
    _write_2x_session(ours, project)

    paths_first = adapter.liveness_signal_paths(plan)
    assert ours in paths_first
    assert plan.metadata["liveness_session_id"] == "bound-first"

    later = grok_session_dir(grok_home, project, "later-peer")
    _write_2x_session(later, project)
    later.touch()

    paths_after = adapter.liveness_signal_paths(plan)
    assert paths_after == _expected_2x_paths(ours)
    assert later not in paths_after
    assert plan.metadata["liveness_session_id"] == "bound-first"


def test_liveness_split_instance_non_resume_uses_plan_snapshot(tmp_path, monkeypatch):
    """#6935: plan-only poller must not treat pre-existing peers as new."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    project = tmp_path / "project"
    project.mkdir()
    grok_home = resolve_grok_home()
    peer = grok_session_dir(grok_home, project, "preexisting-peer")
    _write_2x_session(peer, project)

    builder = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan = builder.build_invocation(
            prompt="supervised",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )
    assert "preexisting-peer" in plan.metadata["liveness_session_dir_snapshot"]

    poller = GrokBuildAdapter()
    sessions_root = grok_home / "agent-host" / "sessions"
    before = poller.liveness_signal_paths(plan)
    assert before == (sessions_root,)
    assert peer not in before
    assert "liveness_session_id" not in plan.metadata

    ours = grok_session_dir(grok_home, project, "ours-after-build")
    _write_2x_session(ours, project)

    after = poller.liveness_signal_paths(plan)
    assert peer not in after
    assert ours in after
    assert plan.metadata["liveness_session_id"] == "ours-after-build"

    later = grok_session_dir(grok_home, project, "even-later")
    _write_2x_session(later, project)
    later.touch()
    pinned = GrokBuildAdapter().liveness_signal_paths(plan)
    assert pinned == _expected_2x_paths(ours)
    assert later not in pinned


def test_liveness_respects_grok_home_override(tmp_path, monkeypatch):
    """#6935: liveness paths follow GROK_HOME (env and plan.env_overrides)."""
    default_home = tmp_path / "default-home"
    default_home.mkdir()
    monkeypatch.setenv("HOME", str(default_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    custom = tmp_path / "custom-grok-home"
    custom.mkdir()
    project = tmp_path / "project"
    project.mkdir()

    monkeypatch.setenv("GROK_HOME", str(custom))
    adapter = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan = adapter.build_invocation(
            prompt="env home",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )
    sessions_root = custom / "agent-host" / "sessions"
    assert adapter.liveness_signal_paths(plan) == (sessions_root,)
    assert not str(sessions_root).startswith(str(default_home / ".grok"))

    override_home = tmp_path / "override-grok-home"
    override_home.mkdir()
    override_root = override_home / "agent-host" / "sessions"
    plan_override = InvocationPlan(
        cmd=[],
        cwd=project,
        env_overrides={"GROK_HOME": str(override_home)},
        metadata={"liveness_session_dir_snapshot": []},
    )
    assert GrokBuildAdapter().liveness_signal_paths(plan_override) == (override_root,)


def test_liveness_shared_adapter_two_plans_no_cross_pin(tmp_path, monkeypatch):
    """#6935 delta: shared adapter must not hand plan A's pin to unpinned plan B."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    project = tmp_path / "project"
    project.mkdir()
    grok_home = resolve_grok_home()
    sessions_root = grok_home / "agent-host" / "sessions"

    adapter = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan_a = adapter.build_invocation(
            prompt="plan A",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )
        plan_b = adapter.build_invocation(
            prompt="plan B",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )

    plan_b.metadata["liveness_session_dir_snapshot"] = ["plan-a-session"]

    session_a = grok_session_dir(grok_home, project, "plan-a-session")
    _write_2x_session(session_a, project)
    assert session_a in adapter.liveness_signal_paths(plan_a)
    assert plan_a.metadata["liveness_session_id"] == "plan-a-session"
    assert adapter.liveness_signal_paths(plan_a) == _expected_2x_paths(session_a)

    paths_b = adapter.liveness_signal_paths(plan_b)
    assert paths_b == (sessions_root,)
    assert session_a not in paths_b
    assert "liveness_session_id" not in plan_b.metadata

    session_b = grok_session_dir(grok_home, project, "plan-b-session")
    _write_2x_session(session_b, project)
    paths_b_bound = adapter.liveness_signal_paths(plan_b)
    assert session_b in paths_b_bound
    assert plan_b.metadata["liveness_session_id"] == "plan-b-session"
    assert session_a not in paths_b_bound
    assert adapter.liveness_signal_paths(plan_b) == _expected_2x_paths(session_b)
    assert plan_a.metadata["liveness_session_id"] == "plan-a-session"


def test_liveness_pinned_dir_deleted_mid_run_stays_bound(tmp_path, monkeypatch):
    """#6935: deleted pinned session dir stays bound (false-dead OK)."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)

    project = tmp_path / "project"
    project.mkdir()
    grok_home = resolve_grok_home()

    adapter = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan = adapter.build_invocation(
            prompt="supervised",
            mode="danger",
            cwd=project,
            model=None,
            task_id=None,
            session_id=None,
            tool_config=None,
        )

    pinned = grok_session_dir(grok_home, project, "pinned-then-gone")
    _write_2x_session(pinned, project)
    assert pinned in adapter.liveness_signal_paths(plan)
    assert plan.metadata["liveness_session_id"] == "pinned-then-gone"
    assert adapter.liveness_signal_paths(plan) == _expected_2x_paths(pinned)

    shutil.rmtree(pinned)
    peer = grok_session_dir(grok_home, project, "alive-peer")
    _write_2x_session(peer, project)
    peer.touch()

    after = adapter.liveness_signal_paths(plan)
    assert after == _expected_2x_paths(pinned)
    assert peer not in after
    assert plan.metadata["liveness_session_id"] == "pinned-then-gone"


@pytest.mark.parametrize("structured", [False, True])
def test_runtime_identity_survives_invocation_plan_and_structured_output(tmp_path, structured):
    plan = InvocationPlan(cmd=["grok", "-m", "grok-4.7"], cwd=tmp_path, metadata={"output_schema": {"type": "object"}} if structured else {})
    result = GrokBuildAdapter().parse_response(stdout=json.dumps({"text": "VERDICT: APPROVE", "structuredOutput": {"verdict": "APPROVE"}, "stopReason": "end_turn", "modelUsage": {"grok-4.7-build": {"modelCalls": 1}}}), stderr="", returncode=0, output_file=None, plan=plan)
    assert result.ok
    assert result.substitution["requested_model"] == "grok-4.7"
    assert result.substitution["actual_model"] == "grok-4.7-build"
    assert result.substitution["source"] == "grok-model-usage"


_GROK_2_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "grok"


@pytest.mark.parametrize("mode,tool_config", [
    ("workspace-write", None),
    ("danger", None),
    ("read-only", {"reviewer_tools": True}),
])
def test_grok_2_x_omits_unsupported_agent_flag(tmp_path, mode, tool_config):
    """Defect class (Grok Build 2.0.31): passing --agent fails immediately on the unified background service."""
    plan = _build("run check", tmp_path, mode=mode, tool_config=tool_config)
    try:
        assert "--agent" not in plan.cmd
    finally:
        GrokBuildAdapter().cleanup_invocation(plan)


def test_grok_2_x_parses_real_streaming_messages_and_json_resume_tokens(tmp_path):
    """Defect class (Grok Build 2.0.31): parse_response leaves tokens=None even though 2.0.31 reports usage."""
    plan = InvocationPlan(cmd=["grok", "-m", "grok-4.7"], cwd=tmp_path)
    stream_stdout = (_GROK_2_FIXTURES / "streaming_messages_2_0_31.jsonl").read_text(encoding="utf-8")
    stream_res = GrokBuildAdapter().parse_response(
        stdout=stream_stdout, stderr="", returncode=0, output_file=None, plan=plan,
    )
    assert stream_res.ok
    assert stream_res.session_id == "session-2-0-31-sample"
    assert stream_res.substitution["actual_model"] == "grok-4.7"
    assert stream_res.tokens == 34727

    json_stdout = (_GROK_2_FIXTURES / "json_resume_2_0_31.json").read_text(encoding="utf-8")
    json_res = GrokBuildAdapter().parse_response(
        stdout=json_stdout, stderr="", returncode=0, output_file=None, plan=plan,
    )
    assert json_res.ok
    assert json_res.response == "OK-1"
    assert json_res.session_id == "session-2-0-31-resumed"
    assert json_res.substitution["actual_model"] == "grok-4.7"
    assert json_res.tokens == 17769


def test_grok_2_x_session_dir_and_liveness_use_agent_host_sessions(tmp_path, monkeypatch):
    """Defect class (Grok Build 2.0.31): sessions moved to ~/.grok/agent-host/sessions/<id>/ without events.jsonl."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("GROK_HOME", raising=False)
    project = (tmp_path / "project").resolve()
    project.mkdir()
    other = (tmp_path / "other").resolve()
    other.mkdir()

    grok_home = resolve_grok_home()
    assert grok_session_dir(grok_home, project, "sid-1") == grok_home / "agent-host" / "sessions" / "sid-1"

    adapter = GrokBuildAdapter()
    with patch("lu_machinery.agent_runtime.adapters.grok_build.shutil.which", return_value=FAKE_GROK):
        plan = adapter.build_invocation(
            prompt="work", mode="workspace-write", cwd=project, model=None,
            task_id=None, session_id=None, tool_config=None,
        )

    other_dir = grok_session_dir(grok_home, other, "other-cwd-session")
    other_dir.mkdir(parents=True)
    (other_dir / "meta.json").write_text(json.dumps({"workspacePaths": [str(other)]}), encoding="utf-8")
    assert other_dir not in adapter.liveness_signal_paths(plan)

    ours = grok_session_dir(grok_home, project, "our-2x-session")
    ours.mkdir(parents=True)
    (ours / "meta.json").write_text(json.dumps({"workspacePaths": [str(project)]}), encoding="utf-8")
    (ours / "usage.json").write_text("{}", encoding="utf-8")
    paths = adapter.liveness_signal_paths(plan)
    assert ours in paths
    assert (ours / "usage.json") in paths
    assert (ours / "grok-last-active-at") in paths
    assert (ours / "events.jsonl") not in paths


@pytest.mark.parametrize("model", [
    "claude-opus-5-6", "gpt-6.2-sol", "gemini-4-neon", "deepseek-v41-flash-1017", "kimi-k3", "auto", "default",
])
def test_grok_2_x_refuses_paid_third_party_models(tmp_path, monkeypatch, model):
    """Defect class (Ultra plan billing): third-party models on Grok Build 2.x are refused by default."""
    monkeypatch.setattr(
        "lu_machinery.agent_runtime.adapters.grok_build._grok_allowed_models",
        lambda: frozenset({model}),
    )
    with pytest.raises(ValueError, match="PAID_THIRD_PARTY_MODEL_REFUSED"):
        _build("work", tmp_path, mode="workspace-write", model=model)


def test_grok_2_x_third_party_grant_allows_listed_models_only_until_end_date(tmp_path, monkeypatch):
    """Defect class: third-party credit-grant config must allow listed models before end date and refuse after or absent."""
    from datetime import UTC, date, datetime, timedelta

    from lu_machinery.agent_runtime.adapters.grok_build import refuse_paid_third_party_model

    today = datetime.now(UTC).date()
    end_date = today + timedelta(days=10)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    override = cfg / "model_catalog.yaml"
    override.write_text(
        f"policy:\n  grok_app_third_party_grant:\n    models: [claude-opus-5-6]\n    until: {end_date.isoformat()!r}\n",
        encoding="utf-8",
    )
    override.chmod(0o600)
    monkeypatch.setenv("LU_CONFIG_DIR", str(cfg))

    assert refuse_paid_third_party_model("claude-opus-5-6", today=today) is None
    assert refuse_paid_third_party_model("claude-opus-5-6", today=end_date) is None
    assert refuse_paid_third_party_model("cursor:claude-opus-5-6", today=today) is None
    # Unlisted third-party models and auto remain refused even while the grant is active.
    unlisted = refuse_paid_third_party_model("gpt-6.2-sol", today=today)
    assert unlisted is not None and "PAID_THIRD_PARTY_MODEL_REFUSED" in unlisted
    auto_err = refuse_paid_third_party_model("auto", today=today)
    assert auto_err is not None and "PAID_THIRD_PARTY_MODEL_REFUSED" in auto_err
    # After the end date, previously granted models are refused with a sentence naming the date.
    expired = refuse_paid_third_party_model("claude-opus-5-6", today=end_date + timedelta(days=1))
    assert expired is not None
    assert "PAID_THIRD_PARTY_MODEL_REFUSED" in expired
    assert end_date.isoformat() in expired
    # Grok and Composer remain allowed regardless of grant expiry.
    assert refuse_paid_third_party_model("grok-4.7", today=end_date + timedelta(days=1)) is None
    assert refuse_paid_third_party_model("composer-2", today=date(2030, 1, 1)) is None

    # Missing or malformed grant fails closed.
    override.write_text("policy:\n  grok_app_third_party_grant:\n    models: [claude-opus-5-6]\n    until: not-a-date\n", encoding="utf-8")
    malformed = refuse_paid_third_party_model("claude-opus-5-6", today=today)
    assert malformed is not None and "PAID_THIRD_PARTY_MODEL_REFUSED" in malformed


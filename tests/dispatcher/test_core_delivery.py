"""Trusted rules at the final ordinary-launch boundary, without provider requests."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import runtime_context
from lu_machinery.dispatcher.providers import PROVIDERS, agy
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.lib import rules_core
from tests.helpers.product_tree import configured_roots  # noqa: F401


def _cursor_agent(directory):
    """A cursor-agent stand-in that reports the legacy build for --version (the launch identifies its build)."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cursor-agent").write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 2026.12.01-2cce722\n")
    (directory / "cursor-agent").chmod(0o755)
    return str(directory)






def spec_at(tmp_path, provider):
    checkout = tmp_path / "checkout"
    if provider == "muse":
        subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, timeout=30)
        checkout = tmp_path / ".worktrees/dispatch/muse/delivery"
    checkout.mkdir(parents=True)
    brief = tmp_path / "brief"
    brief.write_bytes(b"Original brief\r\n")
    model = "grok-4.7" if provider == "grok" else "stub"  # the native Grok CLI runs only its admitted model
    return TaskSpec("delivery", provider, model, "high", "workspace-write", checkout, brief, tmp_path / "result")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_missing_core_refuses_before_adapter_side_effects(tmp_path, monkeypatch, provider):
    """Defect class: missing trusted rules permit schema/file creation or provider launch."""
    spec = spec_at(tmp_path, provider)
    missing = tmp_path / "missing-rules"
    release_path = rules_core.machinery_path
    monkeypatch.setattr(rules_core, "machinery_path", lambda rel:
                        missing / "core.md" if rel == rules_core.CORE_REL else release_path(rel))
    adapter = Mock()
    monkeypatch.setattr(runtime_context.providers, "load", adapter)
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(rules_core.RulesCoreMissing):
        runtime_context.build(spec, {})
    adapter.assert_not_called()
    assert sorted(tmp_path.rglob("*")) == before


def test_correction_launch_prepares_core_after_selecting_final_prompt(tmp_path):
    """Defect class: a fresh correction launch overwrites its already-prepared rules context."""
    spec = spec_at(tmp_path, "cursor")
    correction = b"Keep the same verdict.\nPrevious reply: valid finding.\r\n"
    invocation = runtime_context.build(spec, {"PATH": _cursor_agent(tmp_path / "bin")}, launch_prompt=correction)
    assert invocation.stdin.startswith(rules_core.core_block().encode())
    assert invocation.stdin.endswith(correction)
    assert b"Original brief" not in invocation.stdin
    assert spec.prompt_file.read_bytes() == b"Original brief\r\n"
    assert "--force" in invocation.argv


def test_cursor_structured_review_launch_requires_tools_to_finish_before_final_object(tmp_path):
    """A Cursor review can lose its verdict when tool follow-up text arrives after it."""
    spec = replace(
        spec_at(tmp_path, "cursor"),
        mode="read-only",
        options={"require_review_verdict": "True", "review_profile": "code"},
    )
    env = {"PATH": _cursor_agent(tmp_path / "bin")}
    brief = b"Original brief\r\n"
    wait_for_tools = b"Finish every tool call, including background checks, before sending a verdict."
    single_object = b"Return exactly one code-review-findings.v1 JSON object"
    resend = (
        b"If any delayed tool or subagent notification arrives after your verdict, "
        b"even when no more verification is needed and its result is already included, "
        b"never write prose; finish any remaining work and resend only the complete bare JSON object."
    )

    invocation = runtime_context.build(spec, env)
    assert invocation.stdin.endswith(brief)
    for instruction in (wait_for_tools, single_object, resend):
        assert instruction in invocation.stdin.removesuffix(brief)
    assert spec.prompt_file.read_bytes() == brief

    ukrainian = replace(spec, options={**spec.options, "review_profile": "ukrainian"})
    read_only = replace(spec, options={})
    for other in (ukrainian, read_only):
        assert wait_for_tools not in runtime_context.build(other, env).stdin


def test_continuation_keeps_conversation_and_refreshes_core_after_selection(tmp_path):
    """Defect class: AGY resume drops machinery rules when it substitutes the continuation turn."""
    spec = spec_at(tmp_path, "agy")
    first = runtime_context.build(spec, {})
    resumed = runtime_context.build(spec, {}, conversation="existing-conversation")
    first_message = json.loads(first.stdin)["message"]["content"][0]["text"]
    next_message = json.loads(resumed.stdin)["message"]["content"][0]["text"]
    assert "--conversation=existing-conversation" in resumed.argv
    assert next_message.startswith(rules_core.core_block())
    assert next_message.endswith(agy._CONTINUE_TEXT)
    assert "Original brief" in first_message and "Original brief" not in next_message
    # The native continuation selects the original conversation; the new turn retains
    # that history by id and resends current trusted rules, not the original task.
    assert [arg for arg in resumed.argv if arg != "--conversation=existing-conversation"] == first.argv
    assert spec.prompt_file.read_bytes() == b"Original brief\r\n"
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n" + r'''
import json,os,pathlib,sys
state = pathlib.Path(os.environ["CAPTURE"])
history = json.loads(state.read_text()) if state.exists() else []
if history:
    assert "--conversation=existing-conversation" in sys.argv
history.append(json.loads(sys.stdin.read())["message"]["content"][0]["text"])
state.write_text(json.dumps(history))
print(json.dumps(history))
''')
    binary.chmod(0o755)
    env = {"PATH": str(tmp_path) + os.pathsep + os.defpath, "CAPTURE": str(tmp_path / "history")}
    for invocation in (first, resumed):
        captured = subprocess.run(invocation.argv, input=invocation.stdin, env=env, cwd=spec.worktree,
                                  capture_output=True, timeout=10)
        assert captured.returncode == 0, captured.stderr.decode()
    assert json.loads(captured.stdout) == [first_message, next_message]


def test_launch_reads_current_core_instead_of_preflight_snapshot(tmp_path, monkeypatch):
    """Defect class: a changed or removed core after preflight launches stale instructions."""
    spec = replace(spec_at(tmp_path, "muse"), mode="read-only")
    source = tmp_path / "rules" / "core.md"
    source.parent.mkdir()
    source.write_text("First trusted core\n")
    release_path = rules_core.machinery_path
    monkeypatch.setattr(rules_core, "machinery_path", lambda rel:
                        source if rel == rules_core.CORE_REL else release_path(rel))
    rules_core.require_core()
    source.write_text("Current trusted core\n")
    invocation = runtime_context.build(spec, {})
    launch_file = Path(invocation.argv[invocation.argv.index("--prompt-file") + 1])
    assert "Current trusted core" in launch_file.read_text()
    assert "First trusted core" not in launch_file.read_text()
    source.write_text("")
    prior = launch_file.read_bytes()
    with pytest.raises(rules_core.RulesCoreMissing):
        runtime_context.build(spec, {})
    assert launch_file.read_bytes() == prior


def test_dispatch_uses_preflight_content_seat_despite_sanitized_child_environment(tmp_path, monkeypatch):
    """Defect class: sanitizing provider env silently downgrades the preflight's content seat."""
    from lu_machinery.common.repo_root import PRODUCT_MARKER
    from lu_machinery.dispatcher.environment import child_env

    spec = spec_at(tmp_path, "cursor")
    marker = tmp_path / PRODUCT_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text("product fixture\n")
    addendum = tmp_path / rules_core.CONTENT_ADDENDUM_REL
    addendum.parent.mkdir(parents=True)
    addendum.write_text("Content-seat trusted addendum\n")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(tmp_path))
    monkeypatch.setenv("LU_RULES_SEAT", "content")
    monkeypatch.setenv("PATH", _cursor_agent(tmp_path / "bin") + os.pathsep + os.environ.get("PATH", os.defpath))
    assert rules_core.require_core() == "content"
    env = child_env(spec)
    assert "LU_RULES_SEAT" not in env
    invocation = runtime_context.build(spec, env)
    assert invocation.stdin.startswith(rules_core.core_block("content").encode())
    assert b"Content-seat trusted addendum" in invocation.stdin


@pytest.mark.parametrize("provider", PROVIDERS)
def test_dry_run_constructs_context_transport_without_writes(tmp_path, provider):
    """Defect class: planning a file-backed core transport writes files or requires a task directory."""
    spec = spec_at(tmp_path, provider)
    if provider == "muse":
        spec = replace(spec, mode="read-only")
    spec = replace(spec, final_file=tmp_path / "absent-tasks" / "result", options={"dry_run": "True"})
    before = sorted(tmp_path.rglob("*"))
    invocation = runtime_context.build(spec, {})
    assert sorted(tmp_path.rglob("*")) == before
    if provider == "claude":
        assert "--append-system-prompt-file" in invocation.argv
    if provider in {"muse", "grok"}:
        assert "--prompt-file" in invocation.argv


pytestmark = pytest.mark.usefixtures("sources_product_root")


def test_cursor_review_prompt_carries_installed_findings_schema(tmp_path):
    """A target checkout's schema can differ from the installed gate's schema."""
    from lu_machinery.review.review_contract import SCHEMA_RELATIVE_PATH, packaged_review_schema_bytes

    spec = replace(
        spec_at(tmp_path, "cursor"),
        mode="read-only",
        options={"require_review_verdict": "True", "review_profile": "code"},
    )
    checkout_schema = spec.worktree / "lu_machinery" / SCHEMA_RELATIVE_PATH
    checkout_schema.parent.mkdir(parents=True)
    checkout_schema.write_bytes(b'{"required":["field_only_in_the_reviewed_checkout"]}')
    env = {"PATH": _cursor_agent(tmp_path / "bin")}
    for launch_prompt in (None, b"Correction prompt"):
        invocation = runtime_context.build(spec, env, launch_prompt=launch_prompt)
        assert packaged_review_schema_bytes() in invocation.stdin
        assert checkout_schema.read_bytes() not in invocation.stdin

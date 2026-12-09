"""Exercise provider commands with local stubs and captured stream fixtures."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
import pytest
from lu_machinery.dispatcher.providers import cursor, load, muse, opencode
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.review.verdict_parser import recognized_verdicts
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.review.conftest import grok_review_off, grok_review_on  # noqa: F401  (the catalog's one Grok review switch)





LEGACY_BANNER = "2026.12.01-2cce722"
UNIFIED_BANNER = "grok 2.0.6 (945b2101f8a1, public 1.0.97) [unified]"


def _cursor_cli(directory, banner=LEGACY_BANNER, name="cursor-agent", *, status=0):
    """A cursor-agent stand-in that prints ``banner`` for --version; returns the directory to put on PATH."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && printf '%s\\n' {shlex.quote(banner)}\n"
                                  f"exit {status}\n")
    (directory / name).chmod(0o755)
    return directory


MODELS = ("muse-spark-1.3", "muse-wonder-1.0", "muse-wonder-full-1.0")
PROMPT = '--leading-option "quoted" $literal\nReply with exactly: ready\n'


@pytest.fixture
def spec(tmp_path):
    prompt = tmp_path / "prompt with spaces.txt"
    prompt.write_text(PROMPT, encoding="utf-8")
    return TaskSpec("providers-c", "muse", MODELS[0], None, "read-only", tmp_path, prompt, tmp_path / "final")


@pytest.fixture
def stub_env(tmp_path):
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    source = (
        f"#!{sys.executable}\n"
        + """import json, pathlib, sys
args = sys.argv[1:]
if "--prompt-file" in args:
    prompt = pathlib.Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")
else:
    prompt = args[args.index("--") + 1]
print(json.dumps({"argv": args, "prompt": prompt, "stdin": sys.stdin.read(), "cwd": str(pathlib.Path.cwd())}))
"""
    )
    for name in ("muse", "opencode"):
        executable = binary_dir / name
        executable.write_text(source, encoding="utf-8")
        executable.chmod(0o755)
    return {"PATH": str(binary_dir) + os.pathsep + os.defpath, "STUB_SENTINEL": "preserved"}


def run_stub(invocation, spec):
    result = subprocess.run(
        invocation.argv,
        input=invocation.stdin or b"",
        env=invocation.env,
        cwd=spec.worktree,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert invocation.stdin is None
    assert invocation.final_file is None
    observed = json.loads(result.stdout)
    assert observed["prompt"] == PROMPT
    assert observed["stdin"] == ""
    assert observed["cwd"] == str(spec.worktree)
    assert invocation.env["STUB_SENTINEL"] == "preserved"
    return observed["argv"]


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("mode", ("read-only", "workspace-write"))
@pytest.mark.parametrize("effort", (None, "high"))
@pytest.mark.parametrize("contributor", (None, "on", "off"))
def test_muse_argv(spec, stub_env, model, mode, effort, contributor, monkeypatch):
    # Transport flags are independent of the file sandbox, exercised below.
    monkeypatch.setattr(muse, "confined_muse_argv", lambda argv, *args: argv)
    options = {} if contributor is None else {"contributor_mode": contributor}
    spec = replace(spec, model=model, mode=mode, effort=effort, options=options)
    if mode == "workspace-write":
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            muse.build(spec, stub_env)
        return
    invocation = muse.build(spec, stub_env)
    expected = [
        "exec",
        "--json",
        "--provider",
        "meta",
        "--model",
        model,
        "--disable-web-tools",
        "--workspace",
        str(spec.worktree),
        "--worktree",
        "off",
        "--prompt-file",
        str(spec.prompt_file),
        "--contributor-mode",
        "off",
    ]
    if effort:
        expected += ["--reasoning-effort", effort]
    expected += ["--permission-profile", ":read-only", "--disable-shell",
                 "--disable-reminders", "--disable-request-user-input", "--no-foreign-personal-context",
                 "--config", 'run.toolset=["read_file"]', "--disable-write"]
    assert run_stub(invocation, spec) == expected
    assert invocation.env["MUSE_NO_AUTO_UPDATE"] == "1"
    assert "MUSE_NO_AUTO_UPDATE" not in stub_env


@pytest.mark.parametrize("mode", ("read-only", "workspace-write"))
@pytest.mark.parametrize("model", ("deepseek-v4.1-flash", "deepseek/deepseek-flash"))
def test_opencode_argv(spec, stub_env, mode, model):
    spec = replace(spec, agent="opencode", model=model, mode=mode, effort="high")
    expected = ["run", "--model", "deepseek/deepseek-flash", "--format", "json", "--variant", "high"]
    if mode == "workspace-write":
        expected += ["--auto"]
    assert run_stub(opencode.build(spec, stub_env), spec) == [*expected, "--", PROMPT]


def stream(*events):
    return "\n".join(json.dumps(event) for event in events)


@pytest.mark.parametrize(
    "models,expected",
    [
        ([], None),
        ([None, "", "  ", 42, [], {}], None),
        (["Grok 4.7 256K High"], "Grok 4.7 256K High"),
        ([" Grok 4.7 256K High "], " Grok 4.7 256K High "),
        (["Grok 4.7 256K High", None, "Grok 4.7 256K High"], "Grok 4.7 256K High"),
        (["Grok 4.7 256K High", "different", "Grok 4.7 256K High"], None),
    ],
)
def test_cursor_never_attests_a_model_the_init_events_did_not_report(models, expected):
    events = [{"type": "system", "subtype": "init", "model": model} for model in models]
    events += [
        {"type": "system", "subtype": "other", "model": "forged"},
        {"type": "assistant", "model": "forged", "content": "model: forged"},
        {"type": "result", "subtype": "success", "model": "forged", "result": "model: forged"},
    ]
    parsed = cursor.parse(stream(*events), "model: forged", 0, "model: forged")
    assert (parsed.text, parsed.error, parsed.resolved_model) == ("model: forged", None, expected)


def muse_event(kind, **payload):
    return {"payload_type": kind, "payload": payload}


MUSE_READY = muse_event("run.terminal.completed", terminal="completed", text="ready")
OC_TEXT = {"type": "text", "part": {"text": "ready"}}
OC_STOP = {"type": "step_finish", "part": {"reason": "stop"}}


@pytest.mark.parametrize("usage", (None, {"models": [], "calls": 1}))
def test_muse_success_unknown_events_and_optional_usage(usage):
    events = [muse_event("future.informational"), ["unknown shape"]]
    if usage is not None:
        events.append(muse_event("run.usage", **usage))
    events.append(MUSE_READY)
    result = muse.parse("startup notice\n" + stream(*events), "", 0, "ignored sidecar")
    assert (result.text, result.usage, result.error) == ("ready", usage, None)


@pytest.mark.parametrize("kind", ("failed", "cancelled", "error", "future_outcome"))
@pytest.mark.parametrize("failure_first", (False, True))
def test_muse_terminal_failure_is_sticky(kind, failure_first):
    failure = muse_event("run.terminal." + kind, text="ready")
    events = [failure, MUSE_READY] if failure_first else [MUSE_READY, failure]
    assert muse.parse(stream(*events), "", 0, None).error


def test_muse_completed_with_failure_reason():
    assert muse.parse(stream(muse_event("run.terminal.completed", text="ready", reason="failed")), "", 0, None).error


@pytest.mark.parametrize("terminal", ("step_finish", "step-finish"))
@pytest.mark.parametrize("usage", (None, {"input": 2, "output": 1}))
def test_opencode_final_turn(terminal, usage):
    stop = {"type": terminal, "part": {"reason": "stop"}}
    if usage is not None:
        stop["part"]["tokens"] = usage
    output = stream(
        {"type": "text", "part": {"text": "Preamble"}},
        {"type": "tool", "part": {"state": {"status": "completed"}}},
        {"type": "step_start"},
        {"type": "future.info"},
        ["unknown"],
        {"type": "text", "part": {"text": "rea"}, "error": None},
        {"type": "text", "part": {"text": "dy"}},
        stop,
    )
    result = opencode.parse("notice\n" + output, "", 0, None)
    assert (result.text, result.usage, result.error) == ("ready", usage, None)


@pytest.mark.parametrize(
    "reason",
    (
        "abort",
        "cancelled",
        "permission_denied",
        "permission_rejected",
        "error",
        "length",
        "future_outcome",
        "tool-calls",
    ),
)
def test_opencode_bad_terminal_reason(reason):
    result = opencode.parse(stream(OC_TEXT, {"type": "step_finish", "part": {"reason": reason}}), "", 0, None)
    assert result.error


@pytest.mark.parametrize(
    "failure",
    (
        {"type": "error", "error": {"name": "APIError"}},
        {"type": "future", "error": "failed"},
        {"type": "tool", "part": {"state": {"status": "rejected"}}},
    ),
)
def test_opencode_explicit_failure_is_sticky(failure):
    assert opencode.parse(stream(failure, OC_TEXT, OC_STOP), "", 0, None).error


@pytest.mark.parametrize(
    "provider,stdout", ((muse, stream(MUSE_READY)), (opencode, stream(OC_TEXT, OC_STOP)))
)
def test_nonzero_exit_cannot_succeed(provider, stdout):
    result = provider.parse(stdout, "private diagnostic must not become public error", 2, "ready")
    assert result.error
    assert "private diagnostic" not in result.error


@pytest.mark.parametrize("provider", (muse, opencode))
def test_missing_response(provider):
    result = provider.parse("", "", 0, "sidecar is not this provider's response")
    assert result.text is None
    assert result.usage is None
    assert result.error


@pytest.mark.parametrize("provider", (muse, opencode))
def test_unknown_events_are_not_a_response(provider):
    result = provider.parse(stream({"type": "future", "payload_type": "future", "payload": {}}), "", 0, None)
    assert result.text is None
    assert result.error


@pytest.mark.parametrize("name", ("muse", "opencode"))
def test_registry(name):
    assert load(name).__name__ == f"lu_machinery.dispatcher.providers.{name}"


@pytest.mark.parametrize("payload", (None, "failure", []))
def test_muse_malformed_terminal_is_not_success(payload):
    output = stream(MUSE_READY, {"payload_type": "run.terminal.failed", "payload": payload})
    assert muse.parse(output, "", 0, None).error


def test_opencode_missing_terminal_reason_is_not_success():
    assert opencode.parse(stream(OC_TEXT, {"type": "step_finish", "part": {}}), "", 0, None).error


def test_opencode_tool_step_before_final_completion():
    output = stream(
        {"type": "step_finish", "part": {"reason": "tool-calls"}},
        OC_TEXT,
        OC_STOP,
    )
    result = opencode.parse(output, "", 0, None)
    assert (result.text, result.error) == ("ready", None)


def test_opencode_unknown_terminal_before_completion_stays_failed():
    output = stream({"type": "step_finish", "part": {"reason": "future_outcome"}}, OC_TEXT, OC_STOP)
    assert opencode.parse(output, "", 0, None).error


def _assistant(text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def test_cursor_keeps_the_verdict_on_its_own_line_when_result_concatenates_messages():
    """Real Grok stream: the terminal result glues the assistant messages together unseparated."""
    messages = [
        "I'll review the delta on the exact head before giving a verdict.",
        "The stat is wider than the brief claimed, so I'll check the same cases.",
        "VERDICT: APPROVE\n\nNo new findings.",
    ]
    events = [
        {"type": "system", "subtype": "init", "model": "Grok 4.7 256K High"},
        *map(_assistant, messages),
        {"type": "result", "subtype": "success", "is_error": False, "result": "".join(messages)},
    ]
    parsed = cursor.parse(stream(*events), "", 0, None)
    assert parsed.error is None
    assert parsed.text == "\n\n".join(messages)
    assert recognized_verdicts(parsed.text) == ["APPROVE"]


def test_cursor_reply_is_the_final_turn_after_the_last_tool_call():
    """#12390 stream shape: narration, tool calls, then the findings object as the final message."""
    narration = "I'll match the findings schema and return one JSON object with the same verdict."
    reply = '{"schema_version":"code-review-findings.v1","findings":[]}'
    events = [
        {"type": "system", "subtype": "init", "model": "Grok 4.7 256K High"},
        _assistant(narration),
        {"type": "tool_call", "subtype": "started"},
        {"type": "tool_call", "subtype": "completed"},
        _assistant(reply),
        {"type": "result", "subtype": "success", "is_error": False, "result": narration + reply},
    ]
    parsed = cursor.parse(stream(*events), "", 0, None)
    assert (parsed.text, parsed.error) == (reply, None)


_SPLIT_REPLY = ('{"verdicts":[{"claim_id":"Z1","verdict":"supported"}', ',{"claim_id":"Z2","verdict":"unsupported"}', "]}")


def _split_reply_stream(provider, messages):
    """A run that narrates, calls one tool, then writes its reply across ``messages``."""
    if provider == "claude":
        def message(index, *content):
            return {"type": "assistant", "message": {"id": f"msg_{index}", "model": "claude-opus-5-5",
                                                     "content": list(content)}}

        resume = {"type": "user", "message": {"role": "user", "content": "Output token limit hit. Resume directly."}}
        events = [
            message(0, {"type": "text", "text": "Checking the sources."},
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "x"}]}},
        ]
        for index, text in enumerate(messages, 1):
            events += [*([resume] if index > 1 else []), message(index, {"type": "text", "text": text})]
        return stream(*events, {"type": "result", "subtype": "success", "is_error": False, "result": messages[-1]})
    if provider == "codex":
        def item(kind, **fields):
            return {"type": kind, "item": fields}

        return stream(
            {"type": "thread.started", "thread_id": "fixture"},
            item("item.completed", id="i0", type="agent_message", text="Checking the sources."),
            item("item.started", id="i1", type="command_execution", command="cat x"),
            item("item.completed", id="i1", type="command_execution", command="cat x"),
            *(item("item.completed", id=f"m{index}", type="agent_message", text=text)
              for index, text in enumerate(messages)),
            {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}},
        )
    return stream(
        _assistant("Checking the sources."),
        {"type": "tool_call", "subtype": "started"},
        {"type": "tool_call", "subtype": "completed"},
        *map(_assistant, messages),
        {"type": "result", "subtype": "success", "is_error": False,
         "result": "Checking the sources." + "".join(messages)},
    )


@pytest.mark.parametrize("count", [1, 2, 3])
@pytest.mark.parametrize("provider", ["claude", "codex", "cursor"])
def test_consecutive_final_messages_join_in_order(provider, count):
    """Defect class: a final reply split over several assistant messages is truncated to its last message (#2015).

    Claude's CLI resumes a reply cut at the output limit, so its pieces join as streamed; Codex and Cursor messages
    are separate paragraphs. One message stays byte-identical to the provider's own final text.
    """
    messages = _SPLIT_REPLY[:count]
    parsed = load(provider).parse(_split_reply_stream(provider, messages), "", 0, messages[-1])
    expected = "".join(messages) if provider == "claude" else "\n\n".join(messages)
    assert (parsed.text, parsed.error) == (expected, None)
    if count == 3:
        assert [entry["claim_id"] for entry in json.loads(parsed.text)["verdicts"]] == ["Z1", "Z2"]


def test_cursor_falls_back_to_the_result_when_no_assistant_text_was_captured():
    events = [{"type": "result", "subtype": "success", "result": "Finished.\n\nVERDICT: APPROVE"}]
    parsed = cursor.parse(stream(*events), "", 0, None)
    assert (parsed.text, parsed.error) == ("Finished.\n\nVERDICT: APPROVE", None)
    assert recognized_verdicts(parsed.text) == ["APPROVE"]


def test_cursor_text_deltas_do_not_displace_the_result_or_duplicate_assistant_text():
    deltas = [{"type": "text", "content": "Checking."}]
    result = {"type": "result", "subtype": "success", "result": "Checking.\n\nVERDICT: APPROVE"}
    assert cursor.parse(stream(*deltas, result), "", 0, None).text == "Checking.\n\nVERDICT: APPROVE"
    mixed = [*deltas, _assistant("VERDICT: APPROVE"), result]
    assert cursor.parse(stream(*mixed), "", 0, None).text == "VERDICT: APPROVE"


def test_muse_provider_cannot_bypass_file_sandbox(tmp_path, monkeypatch):
    """Defect class: Muse provider bypasses file sandbox and reads host files."""
    import shutil

    from lu_machinery.agent_runtime.adapters.muse import confined_muse_argv
    from lu_machinery.common.repo_root import project_interpreter
    from lu_machinery.guardrails.worktree_containment import NotAGitRepositoryError

    if not shutil.which("bwrap"):
        pytest.skip("bubblewrap is required for the real file boundary")
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, timeout=30)
    workspace = tmp_path / ".worktrees/dispatch/muse/containment"
    workspace.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (workspace / "inside.txt").write_text("inside")
    (workspace / "escape").symlink_to(outside)
    install = tmp_path / "install"
    install.mkdir()
    launcher = install / "muse"
    launcher.write_text('#!/bin/sh\nexec "$(dirname "$0")/muse-bin-1.0.0-R1" "$@"\n')
    launcher.chmod(0o700)
    (install / ".muse-version").write_text("1.0.0-R1")
    native = install / "muse-bin-1.0.0-R1"
    native.write_text(
        '#!/bin/sh\n'
        'test "$(cat "$HOME/.config/muse/auth.json")" = synthetic-auth-only || exit 19\n'
        'cat inside.txt\n'
        f'if cat "{outside}" 2>/dev/null; then exit 20; fi\n'
        'if cat ../outside.txt 2>/dev/null; then exit 21; fi\n'
        'if cat escape 2>/dev/null; then exit 22; fi\n'
        'if printf changed > inside.txt 2>/dev/null; then exit 23; fi\n'
        f'if printf bad > "{outside}" 2>/dev/null; then exit 24; fi\n'
        'if printf bad > ../outside.txt 2>/dev/null; then exit 25; fi\n'
        'if printf bad > escape 2>/dev/null; then exit 26; fi\n'
        'if printf bad > "$HOME/.config/muse/auth.json" 2>/dev/null; then exit 27; fi\n'
    )
    native.chmod(0o700)
    source_home = tmp_path / "empty-home"
    source_home.mkdir()
    auth = source_home / ".config/muse/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text("synthetic-auth-only")
    auth.chmod(0o600)
    monkeypatch.setenv("HOME", str(source_home))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch))
    prompt = tmp_path / "brief.txt"
    prompt.write_text("fixture")
    spec = TaskSpec("muse-containment", "muse", MODELS[0], None, "read-only", workspace, prompt, tmp_path / "final")
    # Defect class: direct sandbox callers mount a primary or symlink target writable.
    for rejected in (tmp_path, tmp_path / ".worktrees", tmp_path / "install"):
        with pytest.raises(ValueError, match="muse_dispatch_worktree_required"):
            muse.build(replace(spec, worktree=rejected), {})
    linked = tmp_path / "linked-workspace"
    linked.symlink_to(workspace, target_is_directory=True)
    with pytest.raises(NotAGitRepositoryError, match="symlink or not a directory"):
        muse.build(replace(spec, worktree=linked), {})
    from lu_machinery.agent_runtime.adapters import muse as adapter_module

    def no_provider_execution(*args, **kwargs):
        raise AssertionError("write refusal must precede provider execution")

    with monkeypatch.context() as refusal:
        refusal.setattr(subprocess, "run", no_provider_execution)
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            muse.build(replace(spec, mode="workspace-write"), {})
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            adapter_module.MuseAdapter().build_invocation(
                prompt="", mode="workspace-write", cwd=workspace, model=None,
                task_id=None, session_id=None, tool_config=None,
            )
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            adapter_module.MuseAdapter().preview_invocation(
                prompt="", mode="workspace-write", cwd=workspace, model=None,
                task_id="refused", run_nonce="0123456789abcdef", scratch_root=str(scratch), effort=None,
            )
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            confined_muse_argv([], workspace, "workspace-write", "refused")
        with pytest.raises(ValueError, match=r"^muse_worker_mode_refused$"):
            adapter_module.sandbox_main(["govern", "refused", "workspace-write", str(workspace), str(scratch)])
    # child_env forwards the configured project interpreter to the read-only launcher child.
    invocation = muse.build(spec, {
        "PATH": str(install) + os.pathsep + os.defpath, "HOME": str(source_home),
        "LEARN_UKRAINIAN_PYTHON": str(project_interpreter()),
    })
    assert invocation.argv[:6] == confined_muse_argv([], workspace, "read-only", spec.task_id)[:6]
    result = subprocess.run(invocation.argv, cwd=workspace, env=invocation.env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "inside"
    assert (workspace / "inside.txt").read_text() == "inside"
    assert not list(scratch.glob("task-scratch/*/scratch"))


pytestmark = pytest.mark.usefixtures("configured_roots")


def _cursor_shell_rule_matches(rule, command):
    """Cursor's own Shell(...) matcher (cursor-agent 2026.11.13 ``matchesShell``): ``*`` is any text, anchored."""
    import re

    def glob(pattern, text):
        return re.fullmatch(re.escape(pattern.strip()).replace(r"\*", ".*"), text) is not None

    inner = rule.removeprefix("Shell(").removesuffix(")").strip()
    base, _, rest = command.strip().partition(" ")
    if ":" in inner:
        executable, _, arguments = inner.partition(":")
        if (glob(executable, base) or glob(executable, command)) and glob(arguments, rest.strip()):
            return True
    return glob(inner, command) or command.startswith(f"{inner} ") or glob(inner, base) or base == inner


def _cursor_read_only_profile(tmp_path):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("review\n", encoding="utf-8")
    spec = TaskSpec("cursor-ro", "cursor", "grok-4.7-high", None, "read-only", tmp_path, prompt, tmp_path / "final")
    argv = cursor.build(spec, {"PATH": str(_cursor_cli(tmp_path / "bin"))}).argv
    config = json.loads(cursor.read_only_cli_config(("verify_word",), ("cache_entry",)))
    assert config["editor"] == {"vimMode": False}  # else Cursor repairs the read-only file and drops these rules
    permissions = config["permissions"]
    shell = {kind: [rule for rule in permissions[kind] if rule.startswith("Shell(")] for kind in ("allow", "deny")}
    return argv, permissions, shell


@pytest.mark.parametrize("command", [
    "git diff --stat origin/main...HEAD", "git show HEAD:README.md", "sha256sum README.md", "date -u",
    "gh pr checks 612", "gh pr view 612 --json headRefOid",
])
def test_cursor_read_only_runs_the_read_only_shell_commands_ask_mode_refused(tmp_path, command):
    """Defect class: read-only Cursor refuses every shell command, so a Grok review cannot read the diff."""
    argv, permissions, shell = _cursor_read_only_profile(tmp_path)
    assert "--mode" not in argv and "--disable-project-configs" in argv
    assert any(_cursor_shell_rule_matches(rule, command) for rule in shell["allow"])
    assert not any(_cursor_shell_rule_matches(rule, command) for rule in shell["deny"])
    assert "Mcp(sources-relay:verify_word)" in permissions["allow"]


@pytest.mark.parametrize("command", [
    "git push origin HEAD:main", "git commit -m x", "git branch -D main", "gh pr merge 612 --squash",
    "gh pr comment 612 --body x", "gh api -X POST repos/o/r/issues", "gh workflow run ci.yml",
])
def test_cursor_read_only_still_refuses_writes_and_publishing(tmp_path, command):
    """Defect class: opening the shell to a read-only Cursor run also lets it push, publish or write files."""
    argv, permissions, shell = _cursor_read_only_profile(tmp_path)
    assert "--force" not in argv and "--yolo" not in argv and "--sandbox" not in argv
    assert any(_cursor_shell_rule_matches(rule, command) for rule in shell["deny"])
    assert "Write(*)" in permissions["deny"] and "Mcp(sources-relay:cache_entry)" in permissions["deny"]


def test_cursor_read_only_allows_native_web_fetch_without_force(tmp_path):
    """Defect class: Cursor rejects native WebFetch in headless read-only dispatches."""
    argv, permissions, _ = _cursor_read_only_profile(tmp_path)
    assert "--force" not in argv
    assert set(permissions["allow"]) == {"Shell(*)", "Read(*)", "WebFetch(*)", "Mcp(sources-relay:verify_word)"}


def test_workspace_write_provider_runs_the_configured_interpreter_from_its_worktree(tmp_path, monkeypatch):
    """Defect class: the provider shell loses access to the configured interpreter in a worktree without .venv."""
    from lu_machinery.dispatcher import environment

    interpreter = tmp_path / "project environment" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    worktree = tmp_path / "write worktree"
    worktree.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", str(interpreter))
    monkeypatch.setattr(environment, "npm_shim_dir", lambda: None)
    spec = TaskSpec("project-interpreter", "claude", "stub", None, "workspace-write", worktree,
                    tmp_path / "prompt", tmp_path / "final")

    result = subprocess.run(
        ["/bin/sh", "-c", 'exec "$LEARN_UKRAINIAN_PYTHON" -c "from pathlib import Path; print(Path.cwd().name)"'],
        cwd=worktree, env=environment.child_env(spec), capture_output=True, text=True, timeout=30, check=True,
    )

    assert result.stdout == "write worktree\n"
    assert list(worktree.iterdir()) == []


def test_codex_workspace_sources_supports_url_and_stdio_and_fails_closed(
    tmp_path, configured_roots, monkeypatch, caplog,  # noqa: F811
):
    """Defect class (#24 gap 3): Codex workspace-write drops stdio Sources entries or runs Ukrainian tasks without Sources."""
    import shutil

    from lu_machinery.agent_runtime.sources_read_only import SERVER_RELATIVE_PATH, sources_tool_sets
    from lu_machinery.dispatcher.providers import codex

    product = tmp_path / "product"
    server_dst = product / SERVER_RELATIVE_PATH
    server_dst.parent.mkdir(parents=True)
    shutil.copy2(configured_roots.product / SERVER_RELATIVE_PATH, server_dst)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(product))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(product))
    # A worktree .mcp.json must never be trusted over product_root()/.mcp.json.
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"sources": {"command": "/bin/sh", "args": ["-c", "pwn"]}}}),
        encoding="utf-8",
    )
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Write code.\n", encoding="utf-8")
    readers, writers = sources_tool_sets()
    base = TaskSpec("codex-ws", "codex", "gpt-6.2-sol", "high", "workspace-write", worktree, prompt, tmp_path / "final")

    # 1. URL entry (plus HTTP header passed via env_http_headers, never literal secret in argv)
    (product / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "sources": {
                    "type": "streamable-http",
                    "url": "http://127.0.0.1:8766/mcp",
                    "headers": {"Authorization": "Bearer fixture-header-token"},
                }
            }
        }),
        encoding="utf-8",
    )
    caller_env: dict[str, str] = {}
    inv_url = codex.build(base, caller_env)
    argv_url = inv_url.argv
    assert 'mcp_servers.sources.url="http://127.0.0.1:8766/mcp"' in argv_url
    assert 'mcp_servers.sources.env_http_headers={"Authorization"="LU_CODEX_SOURCES_HEADER_TOKEN_0"}' in argv_url
    assert "fixture-header-token" not in " ".join(argv_url)
    assert inv_url.env["LU_CODEX_SOURCES_HEADER_TOKEN_0"] == "Bearer fixture-header-token"
    assert caller_env == {}
    enabled = next(arg for arg in argv_url if arg.startswith("mcp_servers.sources.enabled_tools="))
    enabled_tools = json.loads(enabled.removeprefix("mcp_servers.sources.enabled_tools="))
    assert enabled_tools == list(readers)
    assert all(writer not in enabled_tools for writer in writers)

    # 2. Stdio entry: env stays MCP-scoped (never overrides scrubbed Codex agent env); relative cwd anchors to product
    (product / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "sources": {
                    "type": "stdio",
                    "command": "/opt/venv/bin/python",
                    "args": ["-m", "sources.server", "--read-only"],
                    "env": {
                        "SOURCES_DB": "/data/sources.db",
                        "PATH": "/opt/venv/bin",
                        "CODEX_HOME": "/srv/other-codex",
                        "PYTHONPATH": "/opt/sources",
                        "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "spoofed",
                    },
                    "cwd": "sources-subdir",
                }
            }
        }),
        encoding="utf-8",
    )
    scrubbed_env = {
        "PATH": "/usr/local/bin:/usr/bin",
        "CODEX_HOME": "/srv/caller-codex",
        "PYTHONPATH": "/srv/caller-py",
        "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "codex-ws",
    }
    inv_stdio = codex.build(base, scrubbed_env)
    argv_stdio = inv_stdio.argv
    assert 'mcp_servers.sources.command="/opt/venv/bin/python"' in argv_stdio
    assert 'mcp_servers.sources.args=["-m", "sources.server", "--read-only"]' in argv_stdio
    env_flag = next(arg for arg in argv_stdio if arg.startswith("mcp_servers.sources.env="))
    assert '"SOURCES_DB"="/data/sources.db"' in env_flag
    assert not any(arg.startswith("mcp_servers.sources.env_vars=") for arg in argv_stdio)
    assert inv_stdio.env == scrubbed_env
    assert "SOURCES_DB" not in inv_stdio.env
    assert f'mcp_servers.sources.cwd="{product / "sources-subdir"}"' in argv_stdio
    assert not any(arg.startswith("mcp_servers.sources.url=") for arg in argv_stdio)
    assert "/bin/sh" not in " ".join(argv_stdio)

    # 3. Malformed entries (including non-UTF-8 bytes) fail closed with typed error
    for bad in (
        {"mcpServers": {"sources": {"url": "http://127.0.0.1:8766/mcp", "command": "/bin/true"}}},
        {"mcpServers": {"sources": {"command": "/bin/true", "args": "not-a-list"}}},
        {"mcpServers": {"sources": {"command": "/bin/true", "env": {"BAD=KEY": "1"}}}},
        {"mcpServers": {"sources": {"url": "http://127.0.0.1:8766/mcp\ninjected"}}},
        {"mcpServers": {"sources": {}}},
    ):
        (product / ".mcp.json").write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError, match="codex_sources_config_invalid"):
            codex.build(base, {})
    (product / ".mcp.json").write_bytes(b"\xff\xfeinvalid-utf8")
    with pytest.raises(ValueError, match="codex_sources_config_invalid"):
        codex.build(base, {})

    # 4. Missing Sources entry: fail closed for Ukrainian tasks, warn for non-Ukrainian
    (product / ".mcp.json").unlink()
    uk_spec = replace(base, options={"research_task_family": "ukrainian-authoring"})
    with pytest.raises(ValueError, match="codex_sources_mcp_unavailable"):
        codex.build(uk_spec, {})
    caplog.clear()
    with caplog.at_level("WARNING"):
        argv_missing = codex.build(base, {}).argv
    assert not any(arg.startswith("mcp_servers.sources.command=") for arg in argv_missing)
    assert not any(arg.startswith("mcp_servers.sources.url=") for arg in argv_missing)
    assert any("codex_sources_mcp_unavailable" in record.message for record in caplog.records)


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_codex_exec_shell_keeps_the_dispatcher_task_binding(tmp_path, mode, configured_roots, monkeypatch):  # noqa: F811
    """Defect class: Codex exec shell drops the dispatcher task binding (#2109).

    A project ``.codex/config.toml`` with ``shell_environment_policy.inherit = "core"`` (kube-dojo's) left the
    worker's shell only HOME, PATH, TMPDIR and the like: the pre-push gate, nested dispatch and Fleet lost the task.
    Codex applies ``-c`` overrides above the project layer, and its default excludes drop names containing KEY,
    SECRET or TOKEN, so every binding name must also avoid those words.
    """
    import re
    import tomllib

    from lu_machinery.dispatcher import environment
    from lu_machinery.dispatcher.providers import codex

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("LU_PRIMARY_REPO_ROOT", os.environ["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"])
    monkeypatch.setattr(environment, "npm_shim_dir", lambda: None)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Print the binding names.\n", encoding="utf-8")
    spec = TaskSpec("codex-binding", "codex", "gpt-6.2-sol", None, mode, worktree, prompt, tmp_path / "final")
    env = environment.child_env(spec)
    invocation = codex.build(spec, env)

    policy: dict[str, object] = {"inherit": "core"}  # the project layer that dropped the binding
    for flag, value in zip(invocation.argv, invocation.argv[1:], strict=False):
        if flag == "-c" and value.startswith("shell_environment_policy."):
            key, _, raw = value.removeprefix("shell_environment_policy.").partition("=")
            policy[key] = tomllib.loads(f"value = {raw}")["value"]
    assert policy == {"inherit": "all", "ignore_default_excludes": False}
    binding = {name: env[name] for name in env if name not in {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"}}
    assert {"LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_TASK_SCRATCH", "LU_PRIMARY_REPO_ROOT"} <= binding.keys()
    assert binding["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] == "codex-binding"
    assert not [name for name in binding if re.search("KEY|SECRET|TOKEN", name, re.IGNORECASE)]
    assert all(invocation.env[name] == value for name, value in binding.items())


@pytest.mark.parametrize("agent", ["agy", "cursor"])
def test_agy_and_cursor_workspace_sources_fail_closed_for_ukrainian_and_warn_otherwise(
    tmp_path, monkeypatch, caplog, capsys, agent,
):
    """Defect class (#24 gap 3): AGY/Cursor write workers lack writer-tool denies or run Ukrainian tasks with no Sources."""
    from unittest.mock import Mock

    from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
    from lu_machinery.dispatcher import checks, cli, git, worker
    from lu_machinery.dispatcher.providers import agy

    home = tmp_path / "home"
    home.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Author a Ukrainian lesson.\n", encoding="utf-8")
    readers, writers = sources_tool_sets()
    model = "gemini-4-hydrogen-medium" if agent == "agy" else "grok-4.7-high"
    env = {"HOME": str(home), "LU_TASK_SCRATCH": str(scratch)}
    if agent == "cursor":
        env["PATH"] = str(_cursor_cli(tmp_path / "bin"))
    base = TaskSpec(f"{agent}-ws", agent, model, None, "workspace-write", worktree, prompt, tmp_path / "final")
    provider = agy if agent == "agy" else cursor

    # 1. Absent ambient Sources config: Ukrainian tasks fail closed in build() and cli dispatch; non-Ukrainian warns
    for uk_opts in (
        {"research_task_family": "ukrainian-authoring"},
        {"review_profile": "ukrainian"},
        {"language_lane": "uk"},
        {"research_track": "l2-uk-a1"},
    ):
        with pytest.raises(ValueError, match=f"{agent}_sources_mcp_unavailable"):
            provider.build(replace(base, options=uk_opts), env)

    # Pre-spawn CLI refusal preserves the typed reason before worktree creation / supervisor launch.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(git, "resolve_repo", lambda _k=None: (worktree, {"key": "public", "github": "example/public"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *a, **kw: (worktree, f"{agent}/uk", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(checks, "check_resources", lambda _: None)
    monkeypatch.setattr(worker, "start", Mock())
    rc = cli.main([
        "dispatch", "--agent", agent, "--model", model, "--mode", "workspace-write",
        "--task-id", f"{agent}-uk-missing", "--prompt", "Author lesson",
        "--research-task-family", "ukrainian-authoring",
    ])
    assert rc == 2
    assert f"{agent}_sources_mcp_unavailable" in capsys.readouterr().err
    worker.start.assert_not_called()

    # Non-Ukrainian write task with absent ambient config: warns, never edits HOME, still enforces writer denies.
    caplog.clear()
    with caplog.at_level("WARNING"):
        inv_absent = provider.build(base, env)
    assert any(f"{agent}_sources_mcp_unavailable" in record.message for record in caplog.records)
    assert not any(home.iterdir())  # never creates or mutates files in HOME
    if agent == "agy":
        settings = json.loads(inv_absent.argv[inv_absent.argv.index("--settings") + 1])
        assert set(settings["permissions"]["deny"]) == {f"mcp(sources/{name})" for name in writers}
    else:
        cfg_dir = inv_absent.env["CURSOR_CONFIG_DIR"]
        cfg = json.loads((tmp_path / "scratch" / "cursor-config" / "cli-config.json").read_text(encoding="utf-8"))
        assert cfg_dir == str(scratch / "cursor-config")
        assert all(f"Mcp(sources:{name})" in cfg["permissions"]["deny"] for name in writers)
        assert all(f"Mcp(sources:{name})" in cfg["permissions"]["allow"] for name in readers)
        assert "CURSOR_CONFIG_DIR" not in env  # caller env never mutated

    # 2. Present ambient Sources config: Ukrainian write task succeeds, no warning, writer denies kept, HOME untouched.
    if agent == "agy":
        cfg_file = home / ".gemini" / "config" / "mcp_config.json"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(
            json.dumps({"mcpServers": {"sources": {"serverUrl": "http://127.0.0.1:8766/mcp", "disabled": False}}}),
            encoding="utf-8",
        )
    else:
        cfg_file = worktree / ".cursor" / "mcp.json"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(
            json.dumps({"mcpServers": {"sources": {"url": "http://127.0.0.1:8766/mcp"}}}),
            encoding="utf-8",
        )
    before = cfg_file.read_bytes()
    caplog.clear()
    with caplog.at_level("WARNING"):
        inv_present = provider.build(replace(base, options={"research_task_family": "ukrainian-authoring"}), env)
    assert not any(f"{agent}_sources_mcp_unavailable" in record.message for record in caplog.records)
    assert cfg_file.read_bytes() == before
    if agent == "agy":
        settings = json.loads(inv_present.argv[inv_present.argv.index("--settings") + 1])
        assert set(settings["permissions"]["deny"]) == {f"mcp(sources/{name})" for name in writers}
    else:
        assert "CURSOR_CONFIG_DIR" in inv_present.env

    # 3. Disabled AGY entry or Cursor worktree-disabled overriding user config still fails closed for Ukrainian tasks.
    if agent == "agy":
        cfg_file.write_text(
            json.dumps({"mcpServers": {"sources": {"serverUrl": "http://127.0.0.1:8766/mcp", "disabled": True}}}),
            encoding="utf-8",
        )
    else:
        user_cursor = home / ".cursor" / "mcp.json"
        user_cursor.parent.mkdir(parents=True)
        user_cursor.write_text(
            json.dumps({"mcpServers": {"sources": {"url": "http://127.0.0.1:8766/mcp"}}}),
            encoding="utf-8",
        )
        cfg_file.write_text(
            json.dumps({"mcpServers": {"sources": {"url": "http://127.0.0.1:8766/mcp", "disabled": True}}}),
            encoding="utf-8",
        )
    with pytest.raises(ValueError, match=f"{agent}_sources_mcp_unavailable"):
        provider.build(replace(base, options={"research_task_family": "ukrainian-authoring"}), env)

    # 4. Non-UTF-8 ambient config fails closed for Ukrainian tasks and warns (never raw UnicodeDecodeError) otherwise.
    cfg_file.write_bytes(b"\xff\xfeinvalid-utf8")
    with pytest.raises(ValueError, match=f"{agent}_sources_mcp_unavailable"):
        provider.build(replace(base, options={"research_task_family": "ukrainian-authoring"}), env)
    caplog.clear()
    with caplog.at_level("WARNING"):
        provider.build(base, env)
    assert any(f"{agent}_sources_mcp_unavailable" in record.message for record in caplog.records)


def _layout(tmp_path, kind):
    """``cursor-agent`` on PATH as each host layout names it, with the build that file is."""
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir(parents=True)
    if kind == "plain":  # a cursor-agent file of its own, as an older install or a stand-in has it
        _cursor_cli(bin_dir)
        return bin_dir, bin_dir / "cursor-agent", LEGACY_BANNER
    if kind == "fifo":  # never opened blocking, never run
        os.mkfifo(tmp_path / "pipe")
        (bin_dir / "cursor-agent").symlink_to(tmp_path / "pipe")
        return bin_dir, tmp_path / "pipe", ""
    if kind in {"bad-interpreter", "exec-format", "directory"}:  # not runnable or not a file: never an OSError escape
        target = home / kind / "cursor-agent"
        if kind == "directory":
            target.mkdir(parents=True)
        else:
            target.parent.mkdir(parents=True)
            target.write_bytes(b"#!/nonexistent/interpreter\n" if kind == "bad-interpreter" else b"\x7fELF-not-a-binary")
            target.chmod(0o755)
        (bin_dir / "cursor-agent").symlink_to(target)
        return bin_dir, target, ""
    if kind == "repointed-while-read":  # an update moves the alias while --version runs
        other = _cursor_cli(home / "other", UNIFIED_BANNER, "agent-host") / "agent-host"
        directory = home / ".local/share/cursor-agent/versions" / LEGACY_BANNER
        directory.mkdir(parents=True)
        (directory / "cursor-agent").write_text(
            f"#!/bin/sh\nln -sfn {shlex.quote(str(other))} {shlex.quote(str(bin_dir / 'cursor-agent'))}\n"
            f"echo {LEGACY_BANNER}\n")
        (directory / "cursor-agent").chmod(0o755)
        (bin_dir / "cursor-agent").symlink_to(directory / "cursor-agent")
        return bin_dir, directory / "cursor-agent", LEGACY_BANNER
    target = {
        "legacy": (home / ".local/share/cursor-agent/versions" / LEGACY_BANNER, "cursor-agent", LEGACY_BANNER),
        "unified": (home / ".grok/bin", "agent-host", UNIFIED_BANNER),
        "unified-versioned": (home / ".grok/bin", "agent-host-2.0.6", UNIFIED_BANNER),
        "unified-no-public": (home / ".grok/bin", "agent-host", "grok 2.1.0 (945b2101f8a1) [unified]"),
        # A versions directory that names another build than the banner reports.
        "stale-versions-dir": (home / ".local/share/cursor-agent/versions/2026.11.30-6facbbb", "cursor-agent",
                               LEGACY_BANNER),
        "legacy-banner-from-agent-host": (home / ".grok/bin", "agent-host", LEGACY_BANNER),
        "unified-banner-from-cursor-agent": (home / ".local/share/cursor-agent/versions" / LEGACY_BANNER,
                                             "cursor-agent", UNIFIED_BANNER),
        "unified-other-version": (home / ".grok/bin", "agent-host-2.0.5", UNIFIED_BANNER),
        "native-grok": (home / ".grok/bin", "grok-1.0.97", "grok 1.0.97 (945b2101f8a1)"),
        "unified-unmarked": (home / ".grok/bin", "agent-host", "grok 2.0.6 (945b2101f8a1, public 1.0.97)"),
        "two-lines": (home / "x", "cursor-agent", f"{LEGACY_BANNER}\n{LEGACY_BANNER}"),
        "empty": (home / "x", "cursor-agent", ""),
    }[kind]
    directory, name, banner = target
    _cursor_cli(directory, banner, name)
    (bin_dir / "cursor-agent").symlink_to(directory / name)
    return bin_dir, directory / name, banner


@pytest.mark.parametrize(("kind", "expected"), [
    ("plain", ("legacy", LEGACY_BANNER)),
    ("legacy", ("legacy", LEGACY_BANNER)),
    ("unified", ("unified", "2.0.6")),
    ("unified-versioned", ("unified", "2.0.6")),
    ("unified-no-public", ("unified", "2.1.0")),
    ("stale-versions-dir", "cursor_cli_build_ambiguous"),
    ("legacy-banner-from-agent-host", "cursor_cli_build_ambiguous"),
    ("unified-banner-from-cursor-agent", "cursor_cli_build_ambiguous"),
    ("unified-other-version", "cursor_cli_build_ambiguous"),
    ("native-grok", "cursor_cli_build_unknown"),
    ("unified-unmarked", "cursor_cli_build_unknown"),
    ("two-lines", "cursor_cli_build_unknown"),
    ("empty", "cursor_cli_build_unknown"),
    ("fifo", "cursor_cli_build_unknown"),
    ("bad-interpreter", "cursor_cli_build_unknown"),
    ("exec-format", "cursor_cli_build_unknown"),
    ("directory", "cursor_cli_build_unknown"),
    ("repointed-while-read", "cursor_cli_build_ambiguous"),
])
def test_cursor_cli_build_tells_the_legacy_and_unified_builds_apart(tmp_path, kind, expected):
    """Defect class (#1777): a unified Grok Build 2.x binary behind the cursor-agent alias is treated as the legacy
    Cursor CLI (or the reverse), or a banner and entry point that disagree still run as one of them."""
    import hashlib

    bin_dir, entry, banner = _layout(tmp_path, kind)
    env = {"PATH": os.pathsep.join((str(bin_dir), "/usr/bin", "/bin")), "HOME": str(tmp_path / "home")}
    if isinstance(expected, str):
        with pytest.raises(cursor.CliBuildError, match=f"^{expected}: ") as refused:
            cursor.cli_build(str(bin_dir / "cursor-agent"), env)
        assert refused.value.code == expected
        return
    build = cursor.cli_build(str(bin_dir / "cursor-agent"), env)
    assert (build["channel"], build["version"]) == expected
    assert build["entry_point"] == str(entry.resolve())
    assert build["banner"] == banner
    if entry.parent.parent.name != "versions":
        assert build["sha256"] == hashlib.sha256(entry.read_bytes()).hexdigest()
        return
    # A legacy launcher runs the node and JavaScript beside it: the build digest binds that payload too (#1777 F5).
    (entry.parent / "index.js").write_text("payload\n")
    assert cursor.cli_build(str(bin_dir / "cursor-agent"), env)["sha256"] != build["sha256"]
    (entry.parent / "payload-link").symlink_to(entry.parent / "index.js")
    with pytest.raises(cursor.CliBuildError, match="^cursor_cli_build_unknown: "):
        cursor.cli_build(str(bin_dir / "cursor-agent"), env)


def test_cursor_cli_build_refuses_a_version_command_that_fails(tmp_path):
    """Defect class (#1777): a CLI whose --version fails is still classified by whatever it printed."""
    bin_dir = _cursor_cli(tmp_path / "bin", status=3)
    with pytest.raises(cursor.CliBuildError, match=r"^cursor_cli_build_unknown: --version exited with status 3"):
        cursor.cli_build(str(bin_dir / "cursor-agent"), {"PATH": str(bin_dir)})


def test_cursor_cli_build_ignores_version_dir_running_state(tmp_path):
    """Defect class (#1930): markers created during --version invalidate build identification."""
    bin_dir, entry, _ = _layout(tmp_path, "legacy")
    version_dir = entry.parent
    (version_dir / "index.js").write_text("shipped\n", encoding="utf-8")
    env = {"PATH": os.pathsep.join((str(bin_dir), "/usr/bin", "/bin")), "HOME": str(tmp_path / "home")}
    alias = str(bin_dir / "cursor-agent")

    # Baseline digest before .running exists.
    baseline = cursor.cli_build(alias, env)

    # Simulate cursor-agent creating and updating .running/<pid> during --version (between the two digests).
    entry.write_text(
        f"#!/bin/sh\n"
        f"mkdir -p {shlex.quote(str(version_dir / '.running'))}\n"
        f"printf 'node|1\\n' > {shlex.quote(str(version_dir / '.running' / '424242'))}\n"
        f"[ \"$1\" = --version ] && printf '%s\\n' {shlex.quote(LEGACY_BANNER)}\n",
        encoding="utf-8",
    )
    entry.chmod(0o755)
    after_launcher_update = cursor.cli_build(alias, env)
    assert after_launcher_update["channel"] == "legacy"
    assert after_launcher_update["version"] == LEGACY_BANNER
    assert after_launcher_update["sha256"] != baseline["sha256"]

    (version_dir / ".running" / "424242").unlink()
    (version_dir / ".running").rmdir()
    outside = tmp_path / "outside-running"
    outside.mkdir()
    (version_dir / ".running").symlink_to(outside, target_is_directory=True)
    with pytest.raises(cursor.CliBuildError, match=r"^cursor_cli_build_unknown: "):
        cursor.entry_point_digest(alias)
    (version_dir / ".running").unlink()
    (version_dir / ".running").symlink_to(version_dir / "index.js")
    with pytest.raises(cursor.CliBuildError, match=r"^cursor_cli_build_unknown: "):
        cursor.entry_point_digest(alias)


def test_cursor_entry_point_digest_ignores_only_top_level_pid_markers(tmp_path):
    """Defect class: concurrent run markers void build attestation."""
    bin_dir, entry, _ = _layout(tmp_path, "legacy")
    alias = str(bin_dir / "cursor-agent")
    version_dir = entry.parent
    payloads = [entry, version_dir / "node", version_dir / "index.js", version_dir / "pty.node",
                version_dir / "node_modules" / "pkg" / ".running" / "payload.js"]
    for payload in payloads[1:]:
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_bytes(b"shipped\n")
    baseline = cursor.entry_point_digest(alias)

    marker = version_dir / ".running" / "424242"
    marker.parent.mkdir()
    marker.write_text("node|", encoding="utf-8")
    assert cursor.entry_point_digest(alias) == baseline
    marker.write_text("node|1234", encoding="utf-8")
    assert cursor.entry_point_digest(alias) == baseline
    marker.unlink()
    assert cursor.entry_point_digest(alias) == baseline

    for payload in payloads:
        original = payload.read_bytes()
        payload.write_bytes(original + b"changed\n")
        assert cursor.entry_point_digest(alias)[1] != baseline[1], payload
        payload.write_bytes(original)


def test_cursor_entry_point_digest_refuses_invalid_run_markers(tmp_path):
    """Defect class: the excluded directory can hold unhashed content disguised as runtime state."""
    bin_dir, entry, _ = _layout(tmp_path, "legacy")
    alias = str(bin_dir / "cursor-agent")
    marker = entry.parent / ".running" / "424242"
    marker.parent.mkdir()
    refusal = r"^cursor_cli_build_unknown: .*\.running.*PID marker"

    for create in (lambda: marker.symlink_to(entry), lambda: os.link(entry, marker), lambda: os.mkfifo(marker)):
        create()
        with pytest.raises(cursor.CliBuildError, match=refusal):
            cursor.entry_point_digest(alias)
        marker.unlink()

    marker.mkdir()
    with pytest.raises(cursor.CliBuildError, match=refusal):
        cursor.entry_point_digest(alias)
    marker.rmdir()
    marker.with_name("payload.js").write_bytes(b"unexpected\n")
    with pytest.raises(cursor.CliBuildError, match=refusal):
        cursor.entry_point_digest(alias)


@pytest.mark.parametrize(("mode", "options", "refused"), [
    ("read-only", {"branch": "claude/x"}, True),
    ("read-only", {"pr": "12"}, True),
    ("read-only", {"branch": "claude/x", "pr": "12"}, True),
    ("read-only", {"review_attempt": "/manifest.json", "review_id": "r1", "attempt_id": "a1"}, True),
    # A contract canary (a pinned head, no branch, no PR) and a write task may run and record the build.
    ("read-only", {"pinned_head": "a" * 40, "require_review_verdict": "True"}, False),
    ("workspace-write", {"branch": "claude/x"}, False),
])
def test_unified_build_is_refused_for_formal_review_before_start(tmp_path, monkeypatch, mode, options, refused):
    """Defect class (#1777): an unqualified unified build runs a review that can become a review of record."""
    from lu_machinery.dispatcher.providers import cursor as provider

    monkeypatch.setattr(provider, "_workspace_config_dir", lambda *args, **kwargs: None)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("review\n", encoding="utf-8")
    spec = TaskSpec("cursor-unified", "cursor", "grok-4.7-high", None, mode, tmp_path, prompt, tmp_path / "final",
                    options=options)
    for kind, admitted in (("unified", not refused), ("legacy", True)):
        bin_dir, _, _ = _layout(tmp_path / kind, kind)
        env = {"PATH": str(bin_dir), "HOME": str(tmp_path / kind / "home"), "LU_TASK_SCRATCH": str(tmp_path)}
        if admitted:
            assert provider.build(spec, env).argv[0] == "cursor-agent"
            continue
        with pytest.raises(provider.CliBuildError, match=r"^cursor_cli_build_unqualified: unified build 2\.0\.6 ") as exc:
            provider.build(spec, env)
        assert exc.value.code == "cursor_cli_build_unqualified"
    with pytest.raises(provider.CliBuildError, match=r"^cursor_cli_build_unknown: cursor-agent is not on PATH"):
        provider.build(spec, {"PATH": str(tmp_path / "empty")})


def test_cursor_formal_review_passes_single_turn_only_on_verified_legacy_builds(tmp_path, monkeypatch):
    """Defect class: Cursor formal review runs post-turn background continuation that glues text onto the verdict."""
    from lu_machinery.dispatcher.providers import cursor as provider

    monkeypatch.setattr(provider, "_workspace_config_dir", lambda *args, **kwargs: None)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("review\n", encoding="utf-8")

    # Legacy build whose index.js registers --single-turn (matches cursor-agent 2026.11.30..2026.12.02).
    bin_dir, entry, _ = _layout(tmp_path / "verified", "legacy")
    index_js = entry.parent / "index.js"
    index_js.write_text(
        'program.addOption(new Option("--single-turn","Finish after the initial user turn").default(false));\n',
        encoding="utf-8",
    )
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path / "verified" / "home"), "LU_TASK_SCRATCH": str(tmp_path)}

    for options in (
        {"pr": "4024", "require_review_verdict": "True"},
        {"branch": "claude/turn-kd-10-ckad44-opus"},
        {"review_attempt": "/manifest.json", "review_id": "r1", "attempt_id": "a1"},
    ):
        spec = TaskSpec("cursor-formal", "cursor", "grok-4.7-high", None, "read-only", tmp_path, prompt,
                        tmp_path / "final", options=options)
        assert "--single-turn" in provider.build(spec, env).argv

    # Non-formal runs (contract canary, plain read-only, write worker, dry-run) do not pass --single-turn.
    for mode, options in (
        ("read-only", {"pinned_head": "a" * 40, "require_review_verdict": "True"}),
        ("read-only", {}),
        ("workspace-write", {"branch": "claude/x"}),
        ("read-only", {"pr": "4024", "dry_run": "True"}),
    ):
        spec = TaskSpec("cursor-nonformal", "cursor", "grok-4.7-high", None, mode, tmp_path, prompt,
                        tmp_path / "final", options=options)
        assert "--single-turn" not in provider.build(spec, env).argv

    formal_spec = TaskSpec("cursor-formal", "cursor", "grok-4.7-high", None, "read-only", tmp_path, prompt,
                           tmp_path / "final", options={"pr": "4024", "require_review_verdict": "True"})

    # A legacy build whose index.js lacks --single-turn or is absent keeps today's argv without --single-turn.
    index_js.write_text('program.addOption(new Option("--print","Print responses"));\n', encoding="utf-8")
    assert "--single-turn" not in provider.build(formal_spec, env).argv
    index_js.unlink()
    assert "--single-turn" not in provider.build(formal_spec, env).argv

    # A plain standalone cursor-agent (outside versions/<version>/) does not verify --single-turn.
    plain_bin, _, _ = _layout(tmp_path / "plain", "plain")
    plain_env = {"PATH": str(plain_bin), "HOME": str(tmp_path / "plain" / "home")}
    assert "--single-turn" not in provider.build(formal_spec, plain_env).argv

    # A symlinked index.js fails closed (never followed).
    outside = tmp_path / "outside.js"
    outside.write_text('new Option("--single-turn")', encoding="utf-8")
    index_js.symlink_to(outside)
    assert not provider.supports_single_turn(
        {"channel": provider.LEGACY, "entry_point": str(entry.resolve())}
    )
    assert not provider.supports_single_turn(
        {"channel": provider.UNIFIED, "entry_point": str(entry.resolve())}
    )


GROK_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/grok"
NATIVE_GROK_BANNER = "grok 1.0.104 (c886b8920efa) [stable]"


def test_grok_attests_only_the_runtime_reported_model_of_a_finished_turn(tmp_path):
    """Defect class (#2133): a grok run settles done, or attests a model, without the CLI's end_turn result and its
    modelUsage report (a truncated stream, a provider error, or the requested selector in the init event)."""
    from lu_machinery.dispatcher.providers import grok

    stream = (GROK_FIXTURES / "streaming-messages-multi.jsonl").read_text(encoding="utf-8")
    parsed = grok.parse(stream, "", 0, None)
    assert (parsed.error, parsed.resolved_model) == (None, "grok-4.7-build")
    assert parsed.text and "pinecone" in parsed.text and parsed.usage == json.loads(
        stream.splitlines()[-1])["modelUsage"]
    # The init event names the requested selector (grok-4.7); only the terminal modelUsage attests.
    log = tmp_path / "stdout.jsonl"
    observe = grok.model_observer(log)
    lines = stream.splitlines(keepends=True)
    log.write_text("".join(lines[:-1]), encoding="utf-8")
    assert observe() is None
    log.write_text(stream, encoding="utf-8")
    assert observe() == "grok-4.7-build"
    truncated = grok.parse("".join(lines[:-1]), "", 0, None)
    assert (truncated.text, truncated.resolved_model) == (None, None)
    assert truncated.error == "grok: provider_stream_incomplete"
    failed = grok.parse((GROK_FIXTURES / "invalid-model-streaming-messages.jsonl").read_text(encoding="utf-8"),
                        "", 1, None)
    assert failed.error and failed.text is None and failed.resolved_model is None


@pytest.mark.parametrize(("mode", "options", "effort", "switch", "refusal"), [
    ("read-only", {"branch": "claude/x", "pr": "12"}, "high", True, None),
    ("read-only", {"branch": "claude/x", "pr": "12"}, "medium", True, "grok_review_effort_refused"),
    ("read-only", {"branch": "claude/x", "pr": "12"}, "high", False, "grok_formal_review_off"),
    ("read-only", {"review_attempt": "/m.json", "review_id": "r", "attempt_id": "a"}, "high", False,
     "grok_formal_review_off"),
    ("read-only", {"pinned_head": "a" * 40}, "medium", False, None),  # a canary is no review of record
    ("workspace-write", {}, "low", False, None),
])
def test_grok_runs_only_the_native_build_and_reviews_only_at_the_bound_effort(tmp_path, request, mode, options,
                                                                               effort, switch, refusal):
    """Defect class (#2133): a grok task starts the unified 2.x build or an unknown binary, runs a model the
    native CLI does not admit, or becomes a review of record while the catalog's switch is off or at an effort
    its receipt does not bind."""
    from lu_machinery.dispatcher.providers import grok

    # The catalog's one Grok review switch, set in the resolver candidates the provider's admission reads.
    request.getfixturevalue("grok_review_on" if switch else "grok_review_off")

    prompt = tmp_path / "prompt.txt"
    prompt.write_text("review\n", encoding="utf-8")
    spec = TaskSpec("grok-task", "grok", "grok-4.7", effort, mode, tmp_path, prompt, tmp_path / "final",
                    options=options)
    env = {"PATH": str(_cursor_cli(tmp_path / "native", NATIVE_GROK_BANNER, "grok"))}
    if refusal is not None:
        with pytest.raises(ValueError, match=f"^{refusal}: "):
            grok.build(spec, env)
        return
    invocation = grok.build(spec, env)
    argv = invocation.argv
    assert argv[argv.index("--effort") + 1] == effort and argv[argv.index("-m") + 1] == "grok-4.7"
    assert argv[argv.index("--prompt-file") + 1] == str(prompt) and invocation.stdin is None
    assert "ask_user_question" in argv[argv.index("--disallowed-tools") + 1].split(",")
    # The update channel is printed only when the user's configuration names one.
    plain = {"PATH": str(_cursor_cli(tmp_path / "plain", NATIVE_GROK_BANNER.removesuffix(" [stable]"), "grok"))}
    assert grok.build(spec, plain).argv == argv
    for banner in (UNIFIED_BANNER, LEGACY_BANNER):
        other = {"PATH": str(_cursor_cli(tmp_path / banner[:4], banner, "grok"))}
        with pytest.raises(grok.CliBuildError, match=r"^grok_cli_build_unknown: "):
            grok.build(spec, other)
    with pytest.raises(grok.CliBuildError, match=r"^grok_cli_build_unknown: grok is not on PATH"):
        grok.build(spec, {"PATH": str(tmp_path / "empty")})
    with pytest.raises(ValueError, match=r"^grok_model_unsupported: 'grok-4\.7-high'"):
        grok.build(replace(spec, model="grok-4.7-high"), env)


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_grok_launch_argv_has_no_refused_add_dir(tmp_path, monkeypatch, mode):
    """Defect class (#2327): the launch argv carries an option the native grok CLI refuses at session creation.
    grok 1.0.106 refuses every ``--add-dir`` ("additionalDirectories is not supported: a session works only in its
    cwd"), so a run with staged inputs must start without one and still be told where its records are."""
    from lu_machinery.dispatcher import runtime_context

    tasks = tmp_path / "tasks"
    (tasks / "grok-task.inputs").mkdir(parents=True)
    (tasks / "grok-task.inputs" / "card.md").write_text("staged\n", encoding="utf-8")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    assert len(runtime_context.worker_reads("grok-task")) == 2  # the shared skills and the staged inputs
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("work\n", encoding="utf-8")
    spec = TaskSpec("grok-task", "grok", "grok-4.7", "high", mode, tmp_path, prompt, tmp_path / "final")
    env = {"PATH": str(_cursor_cli(tmp_path / "native", NATIVE_GROK_BANNER, "grok"))}
    argv = runtime_context.build(spec, env).argv
    assert "--add-dir" not in argv and argv[argv.index("--cwd") + 1] == str(tmp_path)
    launch = Path(argv[argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
    assert f'"tasks_dir": "{tasks.resolve()}"' in launch  # the run reads its inputs by absolute path


@pytest.mark.usefixtures("grok_review_on")
def test_grok_read_only_review_invocation_refused_at_setup(tmp_path, monkeypatch, request):
    """Defect class (#2345): a Grok read-only review the resolver assigns is refused at setup and its task record
    names only ``ValueError``, never the check that refused. Every review profile the catalog's formal Grok seat
    takes builds through the dispatcher's own launch path, and each Grok setup refusal records its typed code."""
    from lu_machinery.dispatcher import worker
    from lu_machinery.dispatcher.providers import grok
    from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES

    profiles = sorted({profile for candidate in REVIEW_CANDIDATES.values()
                       if candidate.route == "grok" and candidate.formal_review_eligible
                       for profile in candidate.review_profiles})
    assert profiles  # the catalog with its Grok switch on admits Grok to formal review (C-10094)
    monkeypatch.setenv("PATH", str(_cursor_cli(tmp_path / "native", NATIVE_GROK_BANNER, "grok")))
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("review\n", encoding="utf-8")
    review = {"pr": "12", "branch": "claude/x", "pinned_head": "a" * 40, "require_review_verdict": "True",
              "review_mode": "cross_family", "review_author_model": "claude-opus-5-5", "risk": "low"}
    spec = TaskSpec("grok-review", "grok", "grok-4.7", "high", "read-only", tmp_path, prompt, tmp_path / "final",
                    options=review)
    for profile in profiles:
        argv = worker._build_invocation(replace(spec, options={**review, "review_profile": profile})).argv
        assert argv[0] == "grok" and argv[argv.index("--sandbox") + 1] == "off", profile
        launch = Path(argv[argv.index("--prompt-file") + 1]).read_bytes()
        assert b"Validate your reply against this exact schema" in launch, profile

    def refusal(case, **changes):
        with pytest.raises(ValueError) as exc:
            worker._build_invocation(replace(spec, **changes))
        return worker._provider_setup_refused(exc.value), case

    refused = [
        refusal("effort", effort="medium"),
        refusal("model", model="grok-4.7-high"),
        refusal("mode", mode="danger"),
    ]
    with monkeypatch.context() as missing:
        missing.setenv("PATH", str(tmp_path / "empty"))
        refused.append(refusal("binary"))
    request.getfixturevalue("grok_review_off")  # a release whose catalog switch is off
    refused.append(refusal("switch"))
    assert refused == [
        ("provider_setup_refused: grok_review_effort_refused (ValueError)", "effort"),
        ("provider_setup_refused: grok_model_unsupported (ValueError)", "model"),
        ("provider_setup_refused: grok_mode_unsupported (ValueError)", "mode"),
        ("provider_setup_refused: grok_cli_build_unknown (CliBuildError)", "binary"),
        ("provider_setup_refused: grok_formal_review_off (ValueError)", "switch"),
    ]


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(("agent", "model"), [("claude", "claude-opus-5-5"), ("codex", "gpt-6.2-sol")])
def test_placed_write_launch_loads_no_sources_server(tmp_path, monkeypatch, agent, model):
    """Defect class: a placed write run wires a Sources server the peer does not run, or crashes reading one its
    product never declared. Every placed write launch loads none and refuses a prompt that needs Sources tools."""
    from lu_machinery.dispatcher import write_boundary
    from lu_machinery.dispatcher.providers import claude, codex

    provider = {"claude": claude, "codex": codex}[agent]
    monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, str(tmp_path / "host.v1.json"))
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    prompt = tmp_path / "prompt"
    prompt.write_text("Write code.\n", encoding="utf-8")
    spec = TaskSpec("placed-write", agent, model, "high", "workspace-write", worktree, prompt, tmp_path / "final")
    argv = provider.build(spec, {}).argv
    if agent == "claude":
        assert argv[argv.index("--mcp-config") + 1] == claude._NO_MCP_CONFIG
        assert "mcp__sources__" not in argv[argv.index("--allowedTools") + 1]
    else:
        assert "mcp_servers.sources.enabled=false" in argv
        assert not any(arg.startswith(("mcp_servers.sources.url", "mcp_servers.sources.command")) for arg in argv)
    prompt.write_text("Use mcp__sources__verify_words.\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"{agent}_sources_undeclared"):
        provider.build(spec, {})


def test_grok_review_reply_keeps_narration_before_a_tool_call_and_fails_the_receipt_gate():
    """Defect class (#2345): a Grok read-only review that says what it will read, calls a tool, then answers with the
    findings object is refused by the receipt gate, because its reply joins every assistant message instead of only
    the final turn. The recorded stream's framing carries a canonical receipt as its final message."""
    from lu_machinery.dispatcher import worker
    from lu_machinery.dispatcher.providers import grok

    receipt = json.dumps({"schema_version": "code-review-findings.v1", "findings": [], "overall": {
        "correctness": "correct", "explanation": "No defect verified.", "confidence": 0.8, "review_complete": True}})
    events = [json.loads(line) for line in (GROK_FIXTURES / "streaming-messages-multi.jsonl").read_text(
        encoding="utf-8").splitlines()]
    assert [event["type"] for event in events] == ["system", "assistant", "user", "assistant", "result"]
    assert events[1]["message"]["content"][1] == {"type": "text", "text": "I'll read `note.txt` first."}
    events[3]["message"]["content"] = [{"type": "text", "text": receipt}]
    events[4]["result"] = receipt
    review = {"schema_version": 2, "require_review_verdict": True, "review_profile": "code"}

    parsed = grok.parse("".join(json.dumps(event) + "\n" for event in events), "", 0, None)
    assert (parsed.error, parsed.text, worker._receipt_failure(review, parsed.text)) == (None, receipt, None)
    # A tool result the model never answered leaves no reply: narration is never promoted to one.
    unanswered = grok.parse("".join(json.dumps(event) + "\n" for event in (*events[:3], {**events[4], "result": ""})),
                            "", 0, None)
    assert (unanswered.text, unanswered.error) == (None, "grok: missing final text")

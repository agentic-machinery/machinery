"""Primary-dirt audit attribution: the writer task and the kind of checkout (#2402).

Each test is named for the defect class it catches.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lu_machinery.agent_runtime.agy_hook_config import native_hook_command
from lu_machinery.guardrails import primary_dirt_audit as audit
from lu_machinery.hygiene import primary_dirt_cleanup as cleanup
from tests.host_context.conftest import git
from tests.host_context.conftest import host_layout as host_layout

_HOOK = Path(__file__).resolve().parents[2] / "agents_extensions/shared/hooks/audit-primary-checkout-dirt.py"


def _load_hook():
    spec = importlib.util.spec_from_file_location("audit_primary_checkout_dirt_under_test", _HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _checkout(path: Path) -> Path:
    """A standalone checkout on ``main`` with one commit, outside any caller repository."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    path.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=env, timeout=60)
    return path.resolve()


def _attribute(state: Path, dirty: Path, env: dict[str, str]) -> dict:
    audit.take_snapshot(state, "session", "call", [dirty])
    (dirty / "new-dirt.txt").write_text("fixture\n")
    result = audit.finish_call(
        state, session_id="session", tool_use_id="call", command="python script.py", cwd=str(dirty),
        hook_event="PostToolUse", tool_name="Bash", candidates=[dirty], environ=env,
    )
    record, = result["records"]
    return record


def test_audit_record_omits_the_dispatch_task_that_wrote_the_dirt(tmp_path):
    """Defect class: a record of new primary dirt does not name the dispatch task that made it."""
    primary = _checkout(tmp_path / "primary")
    env = {
        "LU_PRIMARY_REPO_ROOT": str(primary), "LU_PRODUCT_ROOT": str(primary),
        "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "fixture-task", "LEARN_UKRAINIAN_DISPATCH_AGENT": "codex",
    }
    record = _attribute(tmp_path / "state", primary, env)

    assert record["x_agent"] == "codex/fixture-task"
    assert "writer: dispatch task fixture-task (agent codex)" in _load_hook()._report([record], "session")
    stored, = (tmp_path / "state" / "records").rglob(f"{record['record_id']}.json")
    assert (audit.load_record(stored).get("task_id"), record.get("agent")) == ("fixture-task", "codex")


def test_non_configured_main_branch_checkout_is_reported_as_the_protected_primary(tmp_path):
    """Defect class: dirt in a main-branch checkout that is not a configured primary (a worker's
    scratch clone) is reported as dirt in the protected primary checkout."""
    primary = _checkout(tmp_path / "primary")
    scratch_clone = _checkout(tmp_path / "scratch-clone")
    env = {"LU_PRIMARY_REPO_ROOT": str(primary), "LU_PRODUCT_ROOT": str(primary)}
    hook = _load_hook()

    clone_record = _attribute(tmp_path / "state", scratch_clone, env)
    clone_report = hook._report([clone_record], "session")
    assert "protected primary checkout" not in clone_report, clone_report
    assert clone_report.startswith("MAIN-BRANCH CHECKOUT DIRTIED during this shell call"), clone_report
    assert clone_record.get("configured_primary") is False

    primary_record = _attribute(tmp_path / "state", primary, env)
    primary_report = hook._report([primary_record], "session")
    assert f"in the protected primary checkout {primary} " in primary_report, primary_report
    assert primary_record.get("configured_primary") is True


@pytest.fixture
def inventory(host_layout, tmp_path):
    extra = _checkout(tmp_path / "separate")
    git(extra, "remote", "add", "origin", "https://github.com/kube-dojo/kube-dojo.github.io.git")
    host_layout.data["repos"]["kube-dojo"] = str(extra)
    host_layout.write()
    return host_layout


def _native(layout, provider, event, *, cwd=None, session="fixture", invocation=None):
    workspace = Path(layout.data["cto"]["workspace"])
    env = {
        **layout.env, "HOME": str(workspace), "PATH": os.defpath, "TMPDIR": str(workspace),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "fixture-task", "LEARN_UKRAINIAN_DISPATCH_AGENT": provider,
    }
    if provider == "claude":
        env["CLAUDE_PROJECT_DIR"] = str(invocation or workspace)
        mode = "claude-audit-hook"
    else:
        mode = "codex-pre-tool-use" if event == "PreToolUse" else "codex-post-tool-use"
    payload = {
        "tool_name": "Bash", "tool_input": {"command": "true", "workdir": str(cwd or workspace)},
        "cwd": str(workspace), "hook_event_name": event, "session_id": session, "tool_use_id": "call",
    }
    return subprocess.run(
        ["/bin/sh", "-c", native_hook_command(mode, python=layout.python)],
        input=json.dumps(payload), cwd=invocation or workspace, env=env,
        capture_output=True, text=True, timeout=60, check=False,
    )


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_standalone_adapter_misses_registered_checkout_or_mislabels_its_writer(inventory, provider):
    roots = set(inventory.data["repos"].values())
    state = audit.state_dir(inventory.env)
    for root in roots:
        (Path(root) / "existing").write_text("already dirty")
    pre = _native(inventory, provider, "PreToolUse")
    assert pre.returncode == 0, pre.stderr
    snapshot = json.loads(audit.snapshot_path(state, "fixture", "call").read_text())
    for root in roots:
        (Path(root) / "new").write_text("fixture")
    post = _native(inventory, provider, "PostToolUse")
    assert post.returncode == 2, post.stderr
    records = [record for _, record in audit.iter_records(state)]
    assert {record["primary_root"] for record in records} == roots == set(snapshot["roots"])
    assert len(records) == len(roots)
    for record in records:
        assert record["configured_primary"] is True
        assert (record["session_id"], record["tool_use_id"]) == ("fixture", "call")
        assert (record["task_id"], record["agent"], record["x_agent"]) == (
            "fixture-task", provider, f"{provider}/fixture-task",
        )
        assert [entry["path"] for entry in record["entries"]] == ["new"]


def test_overlapping_calls_and_missing_snapshot_cannot_claim_exclusive_ownership(inventory):
    root = Path(inventory.data["repos"]["kube-dojo"])
    state = audit.state_dir(inventory.env)
    for provider in ("claude", "codex"):
        pre = _native(inventory, provider, "PreToolUse", cwd=root, session=provider)
        assert pre.returncode == 0, pre.stderr
    (root / "shared").write_text("fixture")
    for provider, event in (("claude", "PostToolUseFailure"), ("codex", "PostToolUse")):
        post = _native(inventory, provider, event, cwd=root, session=provider)
        assert post.returncode == 2, post.stderr
        assert post.stderr.count("PRIMARY CHECKOUT DIRTIED") == 1
    for provider in ("claude", "codex"):
        code, result = cleanup.run(state, provider, [], apply=False)
        assert code == cleanup.EXIT_REFUSED
        assert [row["outcome"] for row in result["results"]] == ["refused:claimed_by_other_session"]

    missing = _native(inventory, "codex", "PostToolUse", session="missing")
    # The native command maps any nonzero audit exit to 2.
    assert missing.returncode == 2 and "pre-call snapshot missing" in missing.stderr
    code, result = cleanup.run(state, "missing", [], apply=False)
    assert code == cleanup.EXIT_NO_RECORD and result["error"] == "no_attribution_record"
    assert (root / "shared").read_text() == "fixture"


def test_ordinary_clone_neither_inherits_workspace_coverage_nor_becomes_configured(inventory, tmp_path):
    clone = _checkout(tmp_path / "clone")
    state = audit.state_dir(inventory.env)
    pre = _native(inventory, "codex", "PreToolUse", cwd=clone, invocation=clone)
    assert pre.returncode == 0, pre.stderr
    snapshot = json.loads(audit.snapshot_path(state, "fixture", "call").read_text())
    assert set(snapshot["roots"]) == {str(clone), inventory.data["repos"]["public"]}
    (clone / "new").write_text("fixture")
    post = _native(inventory, "codex", "PostToolUse", cwd=clone, invocation=clone)
    assert post.returncode == 2 and "MAIN-BRANCH CHECKOUT DIRTIED" in post.stderr
    (_, record), = audit.iter_records(state)
    assert record["primary_root"] == str(clone) and record["configured_primary"] is False


def test_invalidated_registration_does_not_attribute_foreign_dirt_or_mask_valid_root(inventory):
    extra = Path(inventory.data["repos"]["kube-dojo"])
    product = Path(inventory.data["repos"]["public"])
    state = audit.state_dir(inventory.env)
    pre = _native(inventory, "claude", "PreToolUse")
    assert pre.returncode == 0, pre.stderr
    git(extra, "remote", "set-url", "origin", "https://example.invalid/unrelated.git")
    for root in (extra, product):
        (root / "new").write_text("fixture")
    post = _native(inventory, "claude", "PostToolUse")
    assert post.returncode == 2 and "repo_origin_mismatch" in post.stderr
    assert str(extra) in post.stderr
    assert [record["primary_root"] for _, record in audit.iter_records(state)] == [str(product)]


def test_worktree_binding_is_not_a_separate_primary_and_unprotected_branches_are_skipped(inventory, tmp_path):
    extra = Path(inventory.data["repos"]["kube-dojo"])
    linked = tmp_path / "linked"
    git(extra, "worktree", "add", "--detach", str(linked))
    inventory.data["repos"]["hramatka"] = str(linked)
    inventory.write()
    git(extra, "switch", "-c", "topic")
    pre = _native(inventory, "claude", "PreToolUse", cwd=linked)
    assert pre.returncode == 0 and "repo_not_primary" in pre.stderr
    snapshot = json.loads(audit.snapshot_path(audit.state_dir(inventory.env), "fixture", "call").read_text())
    assert set(snapshot["roots"]) == {inventory.data["repos"][key] for key in ("public", "machinery")}


def test_missing_configuration_and_invalid_dispatch_identity_remain_unknown(tmp_path):
    root = _checkout(tmp_path / "primary")
    record = _attribute(tmp_path / "state", root, {
        "LU_PRODUCT_ROOT": "relative", audit.DISPATCH_TASK_ENV: "../task", audit.DISPATCH_AGENT_ENV: "?",
    })
    assert record["configured_primary"] is None
    assert record["task_id"] is record["agent"] is None
    assert record["x_agent"] == ""


@pytest.mark.parametrize("dirty", [False, True])
def test_changed_shell_cwd_does_not_drop_the_original_checkout(inventory, tmp_path, dirty):
    project = Path(inventory.data["repos"]["public"])
    original = Path(inventory.data["repos"]["kube-dojo"])
    pre = _native(inventory, "claude", "PreToolUse", cwd=original, invocation=project)
    assert pre.returncode == 0, pre.stderr
    if dirty:
        (original / "before-cd").write_text("fixture")
    post = _native(inventory, "claude", "PostToolUse", cwd=tmp_path, invocation=project)
    assert post.returncode == (2 if dirty else 0), post.stderr
    records = [record for _, record in audit.iter_records(audit.state_dir(inventory.env))]
    assert [record["primary_root"] for record in records] == ([str(original)] if dirty else [])
    if dirty:
        assert records[0]["configured_primary"] is True


def test_post_call_probes_an_unrelated_checkout_despite_a_valid_snapshot(inventory, tmp_path):
    """Only a lost or invalid snapshot needs Git discovery in the shell's new directory."""
    project = Path(inventory.data["repos"]["public"])
    original = Path(inventory.data["repos"]["kube-dojo"])
    other = _checkout(tmp_path / "other")
    state = audit.state_dir(inventory.env)
    pre = _native(inventory, "claude", "PreToolUse", cwd=original, invocation=project)
    assert pre.returncode == 0, pre.stderr
    (original / "own").touch()
    (other / "unrelated").touch()

    trace = tmp_path / "git.jsonl"
    inventory.env["GIT_TRACE2_EVENT"] = str(trace)
    post = _native(inventory, "claude", "PostToolUseFailure", cwd=other, invocation=project)
    assert post.returncode == 2, post.stderr
    (_, record), = audit.iter_records(state)
    assert record["primary_root"] == str(original)
    assert [entry["path"] for entry in record["entries"]] == ["own"]
    calls = [event["argv"] for event in map(json.loads, trace.read_text().splitlines()) if event["event"] == "start"]
    assert {args[2] for args in calls if args[3:4] == ["status"]} == {str(project), str(original)}
    assert not any(str(other) in args for args in calls)

    audit.snapshot_path(state, "damaged", "call").write_text("{")
    fallback = _native(inventory, "claude", "PostToolUse", cwd=other, invocation=project, session="damaged")
    assert fallback.returncode == 2 and "unrelated" in fallback.stderr
    assert cleanup.run(state, "damaged", [], apply=False)[0] == cleanup.EXIT_NO_RECORD


@pytest.mark.parametrize("invalid", ["loop", "nul"])
def test_unresolvable_tool_directory_cannot_suppress_registered_observations(inventory, tmp_path, invalid):
    cwd = tmp_path / "loop"
    if invalid == "loop":
        cwd.symlink_to(cwd)
    else:
        cwd = "bad\0path"
    pre = _native(inventory, "claude", "PreToolUse", cwd=cwd)
    assert pre.returncode == 0, pre.stderr
    extra = Path(inventory.data["repos"]["kube-dojo"])
    (extra / "new").write_text("fixture")
    post = _native(inventory, "claude", "PostToolUseFailure", cwd=cwd)
    assert post.returncode == 2, post.stderr
    assert [record["primary_root"] for _, record in audit.iter_records(audit.state_dir(inventory.env))] == [str(extra)]


@pytest.fixture
def slow_git(tmp_path):
    """A ``git`` whose ``status`` hangs while the returned flag file exists."""
    directory, flag = tmp_path / "slow-bin", tmp_path / "git-is-slow"
    directory.mkdir()
    stub = directory / "git"
    stub.write_text(f'#!/bin/sh\n[ "$3" = status ] && [ -e "{flag}" ] && exec sleep 60\nexec {shutil.which("git", path=os.defpath)} "$@"\n')
    stub.chmod(0o755)
    return flag


@pytest.fixture
def shell(tmp_path, slow_git, monkeypatch):
    """Run the two audit phases of a call around ``work``, each with a fast or a slow Git."""
    monkeypatch.setenv("PATH", f"{slow_git.parent / 'slow-bin'}{os.pathsep}{os.environ['PATH']}")
    primary, state = _checkout(tmp_path / "primary"), tmp_path / "state"
    env = {"LU_PRIMARY_REPO_ROOT": str(primary), "LU_PRODUCT_ROOT": str(primary)}

    def git_is(late):
        slow_git.touch() if late else slow_git.unlink(missing_ok=True)
        monkeypatch.setattr(audit, "GIT_TIMEOUT_S", 0.3 if late else 30)

    def before(call, session="session", late=False):
        git_is(late)
        return audit.take_snapshot(state, session, call, [primary])

    def after(call, session="session", late=False):
        git_is(late)
        return audit.finish_call(
            state, session_id=session, tool_use_id=call, command=f"run {call}", cwd=str(primary),
            hook_event="PostToolUse", tool_name="Bash", candidates=[primary], environ=env,
        )

    return primary, state, before, after


def _named(result):
    return [(item["command"], [entry["path"] for entry in item["entries"]]) for item in result["late"]]


def test_a_late_look_before_the_call_loses_the_stray_file(shell):
    """Defect class: a write that nobody names because the look before the call got no answer."""
    primary, state, before, after = shell
    assert before("one", late=True)["late"] == [str(primary)]
    (primary / "stray").write_text("fixture")
    result = after("one")
    assert (result["records"], result["unaudited"], _named(result)) == ([], {}, [("run one", ["stray"])])
    text = _load_hook()._report_late(result["late"], "session")
    assert "stray" in text and "may have been dirty before" in text and "--record" not in text
    # Named without proof of who wrote it, so the cleanup command must not delete it.
    assert cleanup.run(state, "session", [], apply=True)[0] == cleanup.EXIT_NO_RECORD
    assert (primary / "stray").exists() and not list((state / "snapshots").iterdir())


@pytest.mark.parametrize("first_late", [False, True])
def test_a_late_look_after_the_call_loses_the_stray_file(shell, first_late):
    """Defect class: the next call taking the stray file of a late call for dirt that was always there."""
    primary, state, before, after = shell
    before("one", late=first_late)
    (primary / "stray").write_text("fixture")
    late = after("one", late=True)
    assert (late["records"], late["late"]) == ([], []) and "next call" in late["unaudited"][str(primary)]
    assert before("two")["roots"] == {str(primary): {"stray": "??"}}
    (primary / "own").write_text("fixture")
    result = after("two")
    assert [entry["path"] for record in result["records"] for entry in record["entries"]] == ["own"]
    assert _named(result) == [("run one", ["stray"])]
    before("three")
    assert _named(after("three")) == [] and not list((state / "snapshots").iterdir())


def test_a_hook_ended_during_its_look_loses_the_stray_file(shell, monkeypatch):
    """Defect class: a provider or deadline ending the hook process, so that nothing of the question is left."""
    primary, _, before, after = shell
    real = audit.look

    def ended(_roots):
        raise KeyboardInterrupt

    for phase in (before, after):
        monkeypatch.setattr(audit, "look", ended)
        with pytest.raises(KeyboardInterrupt):
            phase("one")
        (primary / "stray").write_text("fixture")
    monkeypatch.setattr(audit, "look", real)
    before("two")
    assert _named(after("two")) == [("run one", ["stray"])]


def test_only_a_snapshot_older_than_any_running_call_is_taken_over(shell):
    """Defect class: a lost comparison that no session makes, or a running call losing its own snapshot."""
    primary, state, before, after = shell
    before("lost", session="ended")
    (primary / "stray").write_text("fixture")
    before("two")
    assert _named(after("two")) == []
    lost = audit.snapshot_path(state, "ended", "lost")
    os.utime(lost, (lost.stat().st_mtime - audit.ORPHAN_AFTER_S - 1,) * 2)
    before("three")
    assert _named(after("three")) == [(None, ["stray"])]
    assert not lost.exists()


def test_a_clean_checkout_with_late_looks_reports_nothing(shell):
    """Defect class: a false alarm on every honest command while the server is busy."""
    _, state, before, after = shell
    before("one", late=True)
    after("one", late=True)
    before("two", late=True)
    assert after("two") == {"records": [], "late": [], "unaudited": {}}
    assert not list((state / "snapshots").iterdir())


def test_slow_git_refuses_an_honest_command_or_hides_its_stray_file(inventory, slow_git):
    """Defect class: the deployed guard process refusing a harmless command because git status is slow."""
    workspace = inventory.data["cto"]["workspace"]
    env = {**inventory.env, "HOME": workspace, "CLAUDE_PROJECT_DIR": workspace,
           "PATH": f"{slow_git.parent / 'slow-bin'}{os.pathsep}{os.defpath}"}

    def run(mode, event):
        payload = {"tool_name": "Bash", "tool_input": {"command": "true"}, "cwd": workspace,
                   "hook_event_name": event, "session_id": "busy", "tool_use_id": "call"}
        return subprocess.run(["/bin/sh", "-c", native_hook_command(mode, python=inventory.python)],
                              input=json.dumps(payload), cwd=workspace, env=env, capture_output=True, text=True,
                              timeout=60, check=False)

    slow_git.touch()
    pre = run("claude-bash-guards", "PreToolUse")
    assert (pre.returncode, pre.stdout) == (0, ""), pre.stderr
    slow_git.unlink()
    (Path(inventory.data["repos"]["kube-dojo"]) / "stray").write_text("fixture")
    post = run("claude-audit-hook", "PostToolUse")
    assert post.returncode == 2 and "PRIMARY CHECKOUT DIRTY after a late look" in post.stderr and "stray" in post.stderr

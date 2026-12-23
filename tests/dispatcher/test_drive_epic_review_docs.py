"""Offline walkthrough for detached formal review (#9663).

Dispatch v2 owns task production, waiting and immutable local checkout selection.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from lu_machinery.ai_agent_bridge import _cli
from lu_machinery.ai_agent_bridge import _dispatch_wrappers as wrappers
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.dispatcher import git as dispatch_git
from lu_machinery.dispatcher import store, worker
from lu_machinery.review import record_cf_verdict as recorder
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.review.record_support import APPROVAL_REPLY

REFERENCE = machinery_path("agents_extensions/shared/skills/drive-epic/references/review-merge-cleanup.md")
REPO_ROOT = REFERENCE.parents[5]

HEAD = "a" * 40
NONCE = "run-nonce-fixture"


@pytest.mark.parametrize("window", ["after_hold", "before_open", "after_relaunch"])
def test_pinned_wait_reports_setup_refusal_across_relaunch(tmp_path, monkeypatch, window):
    """A superseded hold must not become a projected crash, a read error or its successor."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    task = "review-fixture"
    hot = store.record_path(task)
    run = dict(task_id=task, schema_version=2, run_nonce=NONCE, pid=None)
    hot.write_text(json.dumps(dict(run, status="spawning", admission_hold={"run_nonce": NONCE})))
    failed = dict(run, status="failed", requested_task_id=task, never_started_reason="setup_refusal")

    def retire():
        hot.write_text(json.dumps(failed))
        store.archive_superseded(hot)

    def relaunch():
        hot.write_text(json.dumps(dict(run, status="done", run_nonce="next")))

    if window == "after_hold":
        def finish_hold(*_args):
            retire()
            relaunch()

        monkeypatch.setattr("lu_machinery.dispatcher.host_admission.heal_dead", finish_hold)
    elif window == "before_open":
        read = store._read_record_text

        def move_before_open(path):
            if path == hot and hot.exists():
                retire()
            return read(path)

        monkeypatch.setattr(store, "_read_record_text", move_before_open)
    else:
        retire()
        relaunch()
        assert worker.wait(task, "next")[1] == 0
        assert worker.wait(task)[0]["run_nonce"] == "next"
        with pytest.raises(ValueError, match="run nonce mismatch"):
            store.read(task, NONCE)  # writers must still see only the current run

    record, rc = worker.wait(task, NONCE, timeout=1)
    assert rc == 1
    assert (record["run_nonce"], record["status"]) == (NONCE, "failed")
    assert record["never_started_reason"] == "setup_refusal"


def test_pinned_wait_checks_both_id_and_nonce_in_archived_collision_names(tmp_path, monkeypatch):
    """A stamped basename can itself be another task id, and a newer run can share its prefix."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    hot = store.record_path("review-fixture")
    cold = tmp_path / store.ARCHIVE_DIR_NAME
    cold.mkdir()
    collision = tmp_path / f"{hot.stem}.20260101T000000Z.archived.json"
    collision.write_text(json.dumps(dict(task_id=collision.stem, run_nonce=NONCE, status="done")))
    hot.write_text(json.dumps(dict(task_id=hot.stem, run_nonce="other", status="done")))
    stamped = cold / f"{hot.stem}.20260102T000000Z.42.archived.json"
    stamped.write_text(json.dumps(dict(task_id=hot.stem, run_nonce=NONCE, status="failed")))
    assert worker.wait(hot.stem, NONCE)[0]["status"] == "failed"


@pytest.mark.parametrize("bad", ["hot", "stamped", "damaged"])
def test_pinned_wait_never_reports_unreadable_history_as_absent(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    hot = store.record_path("review-fixture")
    hot.write_text(json.dumps(dict(task_id=hot.stem, run_nonce=NONCE, status="failed")))
    stamped = store.archive_superseded(hot)
    if bad == "hot":
        hot.mkdir()
    elif bad == "stamped":
        stamped.unlink()
        stamped.mkdir()
    else:
        stamped.write_bytes(b"\\xff")
    code = "TASK_RECORD_DAMAGED" if bad == "damaged" else "TASK_RECORD_UNREADABLE"
    with pytest.raises(store.TaskRecordError, match=code):
        worker.wait(hot.stem, NONCE)


# The two files that set PY. The delivery skills point to the first one.
_DELIVERY_RECIPE_SITES = (
    "agents_extensions/shared/skills/full-send/references/delivery.md",
    "agents_extensions/shared/skills/drive-epic/references/review-merge-cleanup.md",
)


def _first_py_setup(text: str) -> str:
    """The bash fence prefix that assigns PY, inclusive of that assignment."""
    for block in re.findall(r"^```bash\n(.*?)^```", text, re.M | re.S):
        lines = []
        for line in block.splitlines():
            lines.append(line)
            if line.startswith("PY="):
                return "\n".join(lines).strip()
    raise AssertionError("bash fence does not assign PY")


def _runtime_env(lu_python: str | None) -> dict[str, str]:
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")}
    if lu_python is not None:
        env["LU_PYTHON"] = lu_python
    return env


def _make_venv(path: Path) -> Path:
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return path / "bin" / "python"


def _canonical_review_asks():
    """Extract executable ask recipes across the original shared instruction scope."""
    shared = REFERENCE.parents[3]
    recipes = []
    for root in (shared / "skills", shared / "rules"):
        for path in sorted(root.rglob("*.md")):
            body = path.read_text(encoding="utf-8")
            for block in re.findall(r"^```[^\n]*\n(.*?)^```", body, re.M | re.S):
                for line in block.replace("\\\n", " ").splitlines():
                    if "-m lu_machinery.ai_agent_bridge ask-" not in line:
                        continue
                    command = line.split("-m lu_machinery.ai_agent_bridge ", 1)[1]
                    argv = shlex.split(command.replace("ask-<lane>", "ask-claude"))
                    if "--review" in argv or ("--type" in argv and argv[argv.index("--type") + 1] == "review"):
                        recipes.append(pytest.param(argv, id=str(path.relative_to(shared))))
    assert recipes, "canonical formal-review launch inventory must not be empty"
    return recipes


@pytest.mark.parametrize("argv", _canonical_review_asks())
def test_canonical_review_ask_recipes_reach_branch_pin_admission(argv, monkeypatch, tmp_path, capsys):
    """Exercise ask and v2 parsers with a real local branch and pinned Git object."""
    from tests.agent_runtime.test_authoring_review_feasibility import SOL, mini_repo

    repo = mini_repo(tmp_path, monkeypatch)
    head = repo.commit(SOL)
    repo.publish()
    argv = ["feature" if arg == "<branch>" else arg for arg in argv]
    args = _cli._build_parser().parse_args(argv)
    assert args.branch == "feature", "formal review must target the pushed author branch"
    assert args.pr is None
    monkeypatch.setattr(_cli, "require_core_or_exit", lambda _name: None)
    monkeypatch.setattr(_cli.sys, "stdin", io.StringIO("Review the pushed branch."))

    @contextmanager
    def prompt_directory():
        yield tmp_path

    monkeypatch.setattr(wrappers, "_prompt_directory", prompt_directory)
    real_run = subprocess.run
    commands = []
    reply = tmp_path / "review.result"
    reply.write_text("VERDICT: APPROVE\n", encoding="utf-8")

    def native_boundary(command, **kwargs):
        if command[1:4] != ["-I", "-m", "lu_machinery.dispatch"]:
            return real_run(command, **kwargs)
        commands.append(command)
        if "dispatch" in command:
            launch = dispatch_cli.build_parser().parse_args(command[4:])
            assert launch.pinned_head is None
            _path, _branch, base = dispatch_git.worktree_plan(
                repo.root, launch.agent, launch.task_id, launch.pinned_head or launch.branch
            )
            assert base == head
            # V2 does not fetch or enforce a live remote branch freeze.
            assert repo.advance_remote("feature", SOL) != head
            assert dispatch_git.worktree_plan(repo.root, launch.agent, launch.task_id, base)[2] == head
            return subprocess.CompletedProcess(command, 0, f"{launch.task_id}\n{NONCE}\n", "")
        assert "wait" in command and "--run-nonce" not in command
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps(
                {
                    "status": "done",
                    "result_file": str(reply),
                    "worktree_base_sha": head,
                }
            ),
            "",
        )

    monkeypatch.setattr(wrappers.subprocess, "run", native_boundary)
    _cli._handle_acp_compat(args, "claude")
    assert len(commands) == 2
    assert capsys.readouterr().out.strip() == "VERDICT: APPROVE"  # reply, not SHA


def test_detached_exact_head_review_launch_settle_and_publication_guards(monkeypatch, tmp_path, capsys):
    """Retired ask background fails; native dispatch settles by nonce and rejects bad evidence."""
    # Reproduce the formerly documented command through the real ask parser and
    # handler. Refusal occurs before any provider, task, or GitHub boundary.
    ask = _cli._build_parser().parse_args(["ask-codex", "-", "--task-id", "review-fixture", "--background"])
    monkeypatch.setattr(_cli, "require_core_or_exit", lambda _name: None)
    with pytest.raises(SystemExit, match="legacy ask --background is retired"):
        _cli._handle_acp_compat(ask, "codex")
    reference = REFERENCE.read_text(encoding="utf-8")
    assert "`--background` flag is rejected" in reference
    assert "requires_silence_timeout" in reference
    assert "Only terminal task-record" in reference

    # Parse the documented producer with the v2 CLI. Its public
    # contract is detached dispatch. Task fixtures below exercise settlement,
    # not production: run the actual cmd_dispatch nonce-producer test separately.
    launch = dispatch_cli.build_parser().parse_args(
        [
            "dispatch",
            "--agent",
            "claude",
            "--model",
            "claude-opus-5-6",
            "--effort",
            "high",
            "--mode",
            "read-only",
            "--worktree",
            "--task-id",
            "review-fixture",
            "--prompt-file",
            str(tmp_path / "review.md"),
            "--branch",
            "codex/author",
            "--pinned-head",
            HEAD,
            "--require-review-verdict",
            "--review-profile",
            "code",
            "--review-author-model",
            "gpt-6.1-sol",
            "--risk",
            "medium",
        ]
    )
    assert launch.command == "dispatch"
    assert launch.agent == "claude"
    assert launch.mode == "read-only"
    assert launch.worktree == ""
    assert launch.branch == "codex/author"
    assert launch.pinned_head == HEAD
    assert launch.require_review_verdict
    assert launch.review_profile == "code"
    assert launch.review_author_model == "gpt-6.1-sol"
    assert launch.risk == "medium"

    task_root = tmp_path / "tasks"
    task_root.mkdir()
    task_path = task_root / "review-fixture.json"
    task = {
        "task_id": "review-fixture",
        "run_nonce": NONCE,
        "status": "running",
        "agent": "claude",
        "model": "claude-opus-5-6",
        "worktree_branch": "codex/author",
        "worktree_base_sha": HEAD,
        "repository": "owner/repo",
        "started_at": "2026-10-08T00:00:00+00:00",
    }
    task_path.write_text(json.dumps(task), encoding="utf-8")
    (task_root / "review-fixture.result").write_text(APPROVAL_REPLY, encoding="utf-8")
    # The existing producer regression runs cmd_dispatch --dry-run and checks
    # its actual two-line task-id/run-nonce stdout against the persisted record.
    review_task, review_nonce = "review-fixture", NONCE
    assert json.loads(task_path.read_text(encoding="utf-8"))["status"] == "running"

    # A client wait deadline can expire while task state remains running. Its
    # 124 result is not settlement; re-arm the same parsed wait/nonce.
    wait = dispatch_cli.build_parser().parse_args(["wait", review_task, "--run-nonce", review_nonce, "--timeout", "1"])
    assert wait.run_nonce == NONCE
    assert wait.command == "wait"

    def read_task(_task_id, nonce=None):
        state = json.loads(task_path.read_text(encoding="utf-8"))
        if nonce is not None and state["run_nonce"] != nonce:
            raise ValueError("run nonce mismatch")
        return state

    clock = [0.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(store, "read", read_task)
    monkeypatch.setattr(worker, "_observe", lambda record: record)
    monkeypatch.setattr(worker.time, "sleep", lambda _seconds: clock.__setitem__(0, 2.0))
    assert dispatch_cli.main(["wait", review_task, "--run-nonce", review_nonce, "--timeout", "1"]) == 124
    expired = json.loads(capsys.readouterr().out)
    assert expired["status"] == "running"
    assert json.loads(task_path.read_text(encoding="utf-8"))["run_nonce"] == review_nonce

    # Re-arm the same task/run nonce; the worker fixture now reaches terminal
    # done, after which the task record and actual reply can be checked.
    wait.timeout = 10
    clock[0] = 0.0

    def settle(_seconds):
        current = json.loads(task_path.read_text(encoding="utf-8"))
        current["status"] = "done"
        current["result_file"] = str(task_root / "review-fixture.result")
        current["resolved_model"] = "claude-opus-5-6"
        task_path.write_text(json.dumps(current), encoding="utf-8")

    monkeypatch.setattr(worker.time, "sleep", settle)
    assert dispatch_cli.main(["wait", review_task, "--run-nonce", review_nonce, "--timeout", "10"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"

    completed, reply = recorder._task(review_task, task_root)
    assert completed["run_nonce"] == review_nonce
    assert completed["resolved_model"] == "claude-opus-5-6"
    assert recorder.normalize_verdict(reply) == "APPROVED"

    # Publication is permitted only after the PR still names the reviewed
    # branch and SHA. Stub the GitHub lookup at that boundary and prove a moved
    # head prevents the publisher from running.
    monkeypatch.setattr(
        recorder,
        "_pr",
        lambda *_args, **_kwargs: {
            "number": 7,
            "headRefName": "codex/author",
            "headRefOid": "b" * 40,
            "state": "OPEN",
        },
    )
    monkeypatch.setattr(
        recorder,
        "post_commit_status",
        lambda *_args, **_kwargs: pytest.fail("moved head must not publish"),
    )
    # The checkout proves no clean update from the default branch, so the approval is not carried.
    monkeypatch.setattr(recorder, "_review_repository_root", lambda *_args: tmp_path)
    with pytest.raises(recorder.RecordError, match="PR head moved since review"):
        recorder.record(
            review_task,
            pr_number=7,
            task_root=task_root,
            lock_root=tmp_path / "locks",
        )

    # A completed record without its reply is not publishable evidence.
    reply_path = task_path.with_suffix(".result")
    missing_reply = task_root / "missing.reply"
    reply_path.rename(missing_reply)
    with pytest.raises(recorder.RecordError, match="record or reply unavailable"):
        recorder._task(review_task, task_root)
    missing_reply.rename(reply_path)

    # Terminal failure wins over approval-looking reply text.
    failed = dict(completed, status="failed")
    task_path.write_text(json.dumps(failed), encoding="utf-8")
    with pytest.raises(recorder.RecordError, match="review task is not done"):
        recorder._task(review_task, task_root)


@pytest.mark.parametrize(
    "scenario,expected_rc,wait_count",
    [
        ("done", 0, 1),
        ("running_expiry", 0, 2),
        ("spawning_expiry_twice", 0, 3),
        ("done_racing_expiry", 0, 2),
        ("terminal_timeout", 1, 1),
        ("terminal_timeout_racing_expiry", 1, 2),
        ("cancelled_racing_expiry", 1, 2),
        ("cancelled", 1, 1),
        ("stale_nonce", 2, 1),
        ("nonce_drift_after_expiry", 2, 1),
    ],
)
def test_documented_shell_continues_only_same_nonce_wait(tmp_path, scenario, expected_rc, wait_count):
    """Execute the whole fence under set -e, with real cmd_wait/status and offline launch."""
    body = REFERENCE.read_text(encoding="utf-8")
    recipe = next(
        block for block in re.findall(r"^```bash\n(.*?)^```", body, re.M | re.S) if "dispatch_result=" in block
    )
    # The fence resolves PY from LU_PYTHON. Point that binding at the stub and
    # keep the documented shell, parser, flags and continuation logic intact.
    helper = tmp_path / "native_boundary.py"
    helper.write_text(
        """import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, os.environ['RECIPE_REPO'])
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.dispatcher import git as dispatch_git
from lu_machinery.dispatcher import store, worker

argv = sys.argv[1:]
if argv[0] == '-c':
    raise SystemExit(subprocess.run([sys.executable, *argv], check=False).returncode)
assert argv[:2] == ['-m', 'lu_machinery.dispatch']
del argv[:2]
args = dispatch_cli.build_parser().parse_args(argv)
path = Path(os.environ['RECIPE_CALLS'])
calls = json.loads(path.read_text()) if path.exists() else []
calls.append(argv)
path.write_text(json.dumps(calls))
nonce = 'run-nonce-fixture'
if args.command == 'dispatch':
    assert args.pinned_head == 'a' * 40 and args.branch == 'codex/author'
    assert args.require_review_verdict and args.worktree == ''
    print(args.task_id)
    print(nonce)
    raise SystemExit(0)  # launch boundary only; real producer is tested separately

assert args.task_id == 'review-fixture' and args.run_nonce == nonce
scenario = os.environ['RECIPE_SCENARIO']
waits = sum(command[0] == 'wait' for command in calls)
state = {'task_id': args.task_id, 'run_nonce': nonce, 'status': 'done'}
if scenario in ('terminal_timeout', 'cancelled') or (scenario in ('terminal_timeout_racing_expiry', 'cancelled_racing_expiry') and waits > 1):
    state['status'] = 'timeout' if scenario.startswith('terminal_timeout') else 'cancelled'
elif scenario == 'stale_nonce':
    state['run_nonce'] = 'another-run'
elif scenario in ('running_expiry', 'done_racing_expiry', 'nonce_drift_after_expiry', 'terminal_timeout_racing_expiry', 'cancelled_racing_expiry') and waits == 1:
    state['status'] = 'running'
elif scenario == 'spawning_expiry_twice' and waits <= 2:
    state['status'] = 'spawning'
if args.command == 'status':
    if scenario == 'done_racing_expiry':
        state['status'] = 'done'
    if scenario == 'terminal_timeout_racing_expiry':
        state['status'] = 'timeout'
    if scenario == 'cancelled_racing_expiry':
        state['status'] = 'cancelled'
    if scenario == 'nonce_drift_after_expiry':
        state['run_nonce'] = 'another-run'
clock = [0.0]
def read_task(task, requested_nonce=None):
    if requested_nonce is not None and state['run_nonce'] != requested_nonce:
        raise ValueError('run nonce mismatch')
    return state
store.read = read_task
store.tasks_dir = lambda: path.parent / 'tasks'
worker._observe = lambda record: record
worker.time.monotonic = lambda: clock[0]
worker.time.sleep = lambda seconds: clock.__setitem__(0, args.timeout + 1)
raise SystemExit(dispatch_cli.main(argv))
""",
        encoding="utf-8",
    )
    executable = tmp_path / "fixture-python"
    executable.write_text(
        f'#!/bin/bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    call_file = tmp_path / "calls.json"
    result = subprocess.run(
        ["bash", "-c", recipe],
        cwd=Path(os.environ["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"]),
        capture_output=True,
        text=True,
        timeout=45,
        env={
            **{key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
            "LU_PYTHON": str(executable),
            "RECIPE_REPO": str(REFERENCE.parents[5]),
            "RECIPE_CALLS": str(call_file),
            "RECIPE_SCENARIO": scenario,
            "REVIEW_AGENT": "claude",
            "REVIEW_MODEL": "claude-opus-5-6",
            "REVIEW_TASK": "review-fixture",
            "REVIEW_BRIEF": str(tmp_path / "brief.md"),
            "AUTHOR_BRANCH": "codex/author",
            "HEAD_SHA": HEAD,
            "AUTHOR_MODEL": "gpt-6.1-sol",
            "REVIEW_PROFILE": "code",
            "REVIEW_RISK": "medium",
        },
    )
    assert result.returncode == expected_rc, result.stderr
    calls = json.loads(call_file.read_text(encoding="utf-8"))
    assert sum(command[0] == "dispatch" for command in calls) == 1
    waits = [command for command in calls if command[0] == "wait"]
    assert len(waits) == wait_count
    assert all(
        command[1] == "review-fixture" and command[command.index("--run-nonce") + 1] == NONCE for command in waits
    )
    if expected_rc == 0:
        assert json.loads(result.stdout)["status"] == "done"
    elif scenario.startswith("terminal_timeout"):
        assert json.loads(result.stdout)["status"] == "timeout"
    elif scenario in ("stale_nonce", "nonce_drift_after_expiry"):
        assert "run nonce mismatch" in result.stderr


@pytest.mark.parametrize("expiry_kind", ["client", "process"])
@pytest.mark.parametrize(
    "scenario,expected_rc,recovery_waits",
    [
        ("running", 0, 2),
        ("spawning", 0, 2),
        ("done", 0, 1),
        ("drift_after_lookup", 2, 1),
        ("drift_after_expiry", 2, 1),
        ("missing_record", 2, 0),
        ("empty_nonce", 1, 0),
        ("non_string_nonce", 1, 0),
        ("wrong_task_id", 1, 0),
    ],
)
def test_ask_expiry_lookup_and_documented_same_task_continuation(
    monkeypatch, tmp_path, expiry_kind, scenario, expected_rc, recovery_waits
):
    """Real ask parsing/expiry → documented status lookup → nonce-bound wait, offline."""
    from contextlib import redirect_stderr, redirect_stdout

    task_path = tmp_path / "review-fixture.json"
    call_file = tmp_path / "calls.json"
    calls = []
    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    # Test-owned records have no native worker; only its liveness boundary is replaced.
    monkeypatch.setattr(worker, "_observe", lambda record: record)
    clock = [0.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker.time, "sleep", lambda _seconds: clock.__setitem__(0, 2.0))

    @contextmanager
    def prompt_directory():
        yield tmp_path

    monkeypatch.setattr(wrappers, "_prompt_directory", prompt_directory)

    def native_boundary(command, **kwargs):
        assert command[1:4] == ["-I", "-m", "lu_machinery.dispatch"]
        args = dispatch_cli.build_parser().parse_args(command[4:])
        calls.append(command[4:])
        if args.command == "dispatch":
            task_path.write_text(
                json.dumps({"task_id": args.task_id, "run_nonce": NONCE, "status": "running"}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0, f"{args.task_id}\n{NONCE}\n", "")
        assert args.command == "wait" and args.run_nonce is None
        if expiry_kind == "process":
            assert kwargs["timeout"] == args.timeout + wrappers.ASK_REVIEW_WAIT_GRACE_SECONDS
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        monkeypatch.setattr(worker.time, "sleep", lambda _seconds: clock.__setitem__(0, args.timeout + 1))
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = dispatch_cli.main(command[4:])
        assert rc == 124 and json.loads(stdout.getvalue())["status"] == "running"
        assert stderr.getvalue() == ""
        return subprocess.CompletedProcess(command, rc, stdout.getvalue(), stderr.getvalue())

    observed = []
    real_ask = wrappers.run_ask_review_dispatch

    def observe_ask(*args, **kwargs):
        result = real_ask(*args, **kwargs)
        observed.append(result)
        return result

    # Limit these patches to the initial synchronous ask; shell recovery runs real subprocesses.
    with monkeypatch.context() as initial:
        initial.setattr(wrappers.subprocess, "run", native_boundary)
        initial.setattr(wrappers, "run_ask_review_dispatch", observe_ask)
        initial.setattr(_cli, "require_core_or_exit", lambda _name: None)
        initial.setattr(_cli.sys, "stdin", io.StringIO("Review the pushed branch."))
        args = _cli._build_parser().parse_args(
            ["ask-codex", "-", "--review", "--task-id", "review-fixture", "--branch", "codex/author"]
        )
        with pytest.raises(SystemExit) as expiry:
            _cli._handle_acp_compat(args, "codex")
    if expiry_kind == "client":
        signal = "ask-codex review dispatch did not complete: status='running'"
        assert expiry.value.code == signal  # ask exposes a failure message, not wait's rc 124
        assert observed == [{"task_id": "review-fixture", "run_nonce": NONCE, "status": "running", "result_file": None, "response": "", "ok": False, "stderr_excerpt": signal}]
    else:
        signal = "dispatch.py wait timed out at process level"
        assert signal in str(expiry.value.code)
        assert observed == []  # the outer timeout raises rather than returning a task result
    recovery_text = REFERENCE.read_text().split("**Synchronous ask expiry:**", 1)[1].split("```bash", 1)[0]
    assert ("status='running'" if expiry_kind == "client" else signal) in recovery_text
    assert json.loads(task_path.read_text())["run_nonce"] == NONCE
    assert [command[0] for command in calls] == ["dispatch", "wait"]
    call_file.write_text(json.dumps(calls), encoding="utf-8")

    state = json.loads(task_path.read_text())
    if scenario in ("spawning", "done"):
        state["status"] = scenario
    elif scenario == "empty_nonce":
        state["run_nonce"] = ""
    elif scenario == "non_string_nonce":
        state["run_nonce"] = 7
    elif scenario == "wrong_task_id":
        state["task_id"] = "unrelated-task"
    task_path.write_text(json.dumps(state), encoding="utf-8")
    if scenario == "missing_record":
        task_path.rename(tmp_path / "unavailable.json")

    helper = tmp_path / "recovery_boundary.py"
    helper.write_text(
        """import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, os.environ['RECIPE_REPO'])
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.dispatcher import git as dispatch_git
from lu_machinery.dispatcher import store, worker
argv = sys.argv[1:]
if argv[0] == '-c':
    raise SystemExit(subprocess.run([sys.executable, *argv], check=False).returncode)
assert argv[:2] == ['-m', 'lu_machinery.dispatch']
del argv[:2]
args = dispatch_cli.build_parser().parse_args(argv)
assert args.command in ('status', 'wait'), 'recovery must never dispatch'
root = Path(os.environ['RECIPE_ROOT'])
path = root / 'review-fixture.json'
call_file = root / 'calls.json'
calls = json.loads(call_file.read_text())
calls.append(argv)
call_file.write_text(json.dumps(calls))
store.tasks_dir = lambda: root
# Offline native worker liveness boundary only; record reading/status/wait stay real.
worker._observe = lambda record: record
scenario = os.environ['RECIPE_SCENARIO']
waits = sum(command[0] == 'wait' for command in calls) - 1
if args.command == 'wait':
    assert args.task_id == 'review-fixture' and args.run_nonce == 'run-nonce-fixture'
    state = json.loads(path.read_text())
    if scenario == 'drift_after_lookup':
        state['run_nonce'] = 'another-run'
    elif waits > 1:
        state['status'] = 'done'  # settlement only, never an approval/reply fixture
    path.write_text(json.dumps(state))
elif args.run_nonce is not None and scenario == 'drift_after_expiry':
    state = json.loads(path.read_text())
    state['run_nonce'] = 'another-run'
    path.write_text(json.dumps(state))
clock = [0.0]
worker.time.monotonic = lambda: clock[0]
worker.time.sleep = lambda seconds: clock.__setitem__(0, args.timeout + 1)
raise SystemExit(dispatch_cli.main(argv))
""",
        encoding="utf-8",
    )
    executable = tmp_path / "fixture-python"
    executable.write_text(
        f'#!/bin/bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(helper))} "$@"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    blocks = re.findall(r"^```bash\n(.*?)^```", REFERENCE.read_text(), re.M | re.S)
    launch = next(block for block in blocks if "dispatch_result=" in block)
    lookup = next(block for block in blocks if 'status "$REVIEW_TASK")' in block)
    # Execute the documented initialization, recovery fence and existing loop verbatim;
    # substitute only the interpreter boundary, never initialize REVIEW_NONCE in the test.
    initialization = launch.split("# If requires_silence_timeout", 1)[0]
    loop = "while true; do" + launch.split("while true; do", 1)[1]
    env = {key: value for key, value in os.environ.items() if key not in ("REVIEW_NONCE", "PYTHONPATH")}
    result = subprocess.run(
        ["bash", "-c", initialization + lookup + loop],
        cwd=Path(os.environ["LEARN_UKRAINIAN_PRIMARY_REPO_ROOT"]),
        capture_output=True,
        text=True,
        timeout=45,
        env={
            **env,
            "LU_PYTHON": str(executable),
            "RECIPE_REPO": str(REFERENCE.parents[5]),
            "RECIPE_ROOT": str(tmp_path),
            "RECIPE_SCENARIO": scenario,
            "REVIEW_TASK": "review-fixture",
        },
    )
    assert result.returncode == expected_rc, result.stderr
    calls = json.loads(call_file.read_text())
    assert sum(command[0] == "dispatch" for command in calls) == 1
    assert calls[2] == ["status", "review-fixture"]  # live lookup before any continuation
    waits = [command for command in calls[2:] if command[0] == "wait"]
    assert len(waits) == recovery_waits
    assert all(command[command.index("--run-nonce") + 1] == NONCE for command in waits)
    if expected_rc == 0:
        settled = json.loads(result.stdout)
        assert settled == {"task_id": "review-fixture", "run_nonce": NONCE, "status": "done", "result_file": None}
    elif scenario.startswith("drift_"):
        assert "run nonce mismatch" in result.stderr
        assert json.loads(task_path.read_text())["run_nonce"] == "another-run"
    elif scenario == "missing_record":
        assert result.stdout == ""
    else:
        assert "invalid task identity/nonce" in result.stderr


def test_recipes_run_machinery_modules_with_bound_runtime(tmp_path):
    """Defect class: recipe picks a target-checkout venv without lu_machinery.

    Each delivery recipe, run from a target checkout, must import lu_machinery
    with the bound runtime (LU_PYTHON) and refuse when that binding is missing.
    """
    target_root = tmp_path / "target"
    target_root.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(target_root)],
        check=True, capture_output=True, text=True, timeout=30, env=_runtime_env(None),
    )
    target_python = _make_venv(target_root / ".venv")
    machinery_python = _make_venv(tmp_path / "machinery-venv")
    purelib = subprocess.run(
        [str(machinery_python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()
    Path(purelib, "lu_machinery_repo.pth").write_text(f"{REPO_ROOT}\n", encoding="utf-8")
    denied = subprocess.run(
        [str(target_python), "-c", "import lu_machinery"],
        cwd=target_root, capture_output=True, text=True, timeout=30, env=_runtime_env(None),
    )
    assert denied.returncode != 0

    probe = "\"$PY\" -c 'import lu_machinery, sys; print(sys.executable)'"
    bound = _runtime_env(str(machinery_python))
    for relative in _DELIVERY_RECIPE_SITES:
        setup = _first_py_setup((REPO_ROOT / relative).read_text(encoding="utf-8"))
        assert "git-common-dir" not in setup
        assert "missing_interpreter_binding" in setup
        result = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{setup}\n{probe}"],
            cwd=target_root, capture_output=True, text=True, timeout=30, env=bound,
        )
        assert result.returncode == 0, (relative, result.stderr)
        assert result.stdout.strip() == str(machinery_python)

        for label, value in (
            ("unset", None),
            ("empty", ""),
            ("relative", "python"),
            ("missing", str(tmp_path / "missing-python")),
            ("directory", str(tmp_path)),
            ("not-executable", str(tmp_path / "plain")),
        ):
            if label == "not-executable":
                Path(value).write_text("", encoding="utf-8")
            refused = subprocess.run(
                ["bash", "-c", f"set -euo pipefail\n{setup}\n"],
                cwd=target_root, capture_output=True, text=True, timeout=30,
                env=_runtime_env(value),
            )
            assert refused.returncode != 0, (relative, label)
            assert "missing_interpreter_binding" in refused.stderr, (relative, label, refused.stderr)


pytestmark = pytest.mark.usefixtures("configured_roots")

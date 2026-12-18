from __future__ import annotations

import json
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lu_machinery.dispatcher import store, worker
from lu_machinery.dispatcher.cli import build_parser as build_dispatch_parser
from lu_machinery.orchestration import coordinator_handoff
from lu_machinery.orchestration import orchestrator_control as oc
from lu_machinery.orchestration.dispatch_admission import ORPHANED_HOLD_REASON
from tests.helpers.product_tree import configured_roots as configured_roots

pytestmark = pytest.mark.usefixtures("configured_roots")


def _option(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


def _write_task(repo_root: Path, task_id: str, payload: dict) -> Path:
    path = oc.task_state_path(oc.tasks_dir(repo_root), task_id)
    oc.write_json_atomic(path, {"task_id": task_id, **payload})
    return path


def test_start_run_and_add_existing_task(tmp_path: Path, capsys):
    _write_task(tmp_path, "worker-1", {"agent": "codex", "status": "running"})

    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "start-run",
            "--run-id",
            "a1-policy",
            "--description",
            "A1 policy slice",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["run_id"] == "a1-policy"

    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "add-task",
            "--run-id",
            "a1-policy",
            "--task-id",
            "worker-1",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["agent"] == "codex"
    state = oc.load_run_state(tmp_path, "a1-policy")
    assert state is not None
    assert state["tasks"][0]["task_id"] == "worker-1"


def test_inbox_markdown_includes_result_excerpt_and_pr_attention(tmp_path: Path, capsys):
    result_path = tmp_path / "batch_state" / "tasks" / "worker-2.result"
    result_path.parent.mkdir(parents=True)
    result_path.write_text(
        "Opened draft PR: https://github.com/org/repo/pull/42\n\nSummary text.",
        encoding="utf-8",
    )
    _write_task(
        tmp_path,
        "worker-2",
        {
            "agent": "codex",
            "status": "done",
            "started_at": "2026-06-06T10:00:00Z",
            "duration_s": 12.5,
            "result_file": str(result_path),
            "worktree_path": str(tmp_path / ".worktrees/dispatch/codex/worker-2"),
        },
    )
    oc.record_task(tmp_path, "a1-policy", task_id="worker-2", agent="codex")

    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "inbox",
            "--run-id",
            "a1-policy",
            "--include-results",
        ]
    )
    output = capsys.readouterr().out

    assert rc == 0
    assert "# Orchestrator Worker Inbox" in output
    assert "worker-2" in output
    assert "#42" in output
    assert "pr_ready_for_review" in output
    assert "Summary text." in output


def test_inbox_marks_no_deliverable_for_operator_attention(tmp_path: Path, capsys):
    _write_task(
        tmp_path,
        "missing-deliverable",
        {
            "agent": "codex",
            "status": "no_deliverable",
            "started_at": "2026-06-06T10:00:00Z",
            "duration_s": 571.0,
            "no_deliverable_reason": "write_capable_clean_worktree_zero_commits_short_response",
        },
    )
    oc.record_task(tmp_path, "a1-policy", task_id="missing-deliverable", agent="codex")

    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "inbox",
            "--run-id",
            "a1-policy",
            "--format",
            "json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["tasks"][0]["status"] == "no_deliverable"
    assert "no_deliverable" in payload["tasks"][0]["attention"]
    assert payload["tasks"][0]["no_deliverable_reason"] == ("write_capable_clean_worktree_zero_commits_short_response")


def test_inbox_json_reports_missing_recorded_task(tmp_path: Path, capsys):
    oc.record_task(tmp_path, "a1-policy", task_id="missing-worker", agent="codex")

    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "inbox",
            "--run-id",
            "a1-policy",
            "--format",
            "json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["missing"] == [{"task_id": "missing-worker", "reason": "delegate state not found"}]
    assert payload["tasks"][0]["status"] == "missing"


def test_dispatch_dry_run_builds_dispatch_command(tmp_path: Path, capsys):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Do the worker task.", encoding="utf-8")

    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "dispatch",
            "--run-id",
            "a1-policy",
            "--task-id",
            "worker-3",
            "--agent",
            "codex",
            "--mode",
            "danger",
            "--worktree",
            "--prompt-file",
            str(prompt),
            "--owned-path",
            "scripts/one.py",
            "--owned-path",
            "tests/test_one.py",
            "--authoring-review-risk",
            "medium",
            "--dry-run",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    command = payload["command"]

    assert rc == 0
    assert command[:5] == [sys.executable, "-I", "-m", "lu_machinery.dispatch", "dispatch"]
    assert _option(command, "--agent") == "codex"
    assert _option(command, "--task-id") == "worker-3"
    assert _option(command, "--mode") == "danger"
    assert _option(command, "--prompt-file") == str(prompt)
    assert "--worktree" in command
    assert _option(command, "--base") == "origin/main"
    # #9739: delegate.py checks the writer's review scope and planned risk from these.
    owned = [command[i + 1] for i, item in enumerate(command) if item == "--owned-path"]
    assert owned == ["scripts/one.py", "tests/test_one.py"]
    assert _option(command, "--authoring-review-risk") == "medium"
    assert not oc.run_state_path(tmp_path, "a1-policy").exists()


@pytest.mark.parametrize("mode", ["workspace-write", "danger"])
def test_write_dispatch_without_owned_paths_refuses_before_any_prompt_or_delegate(tmp_path: Path, capsys, mode):
    """#9739: a write dispatch is scoped; refuse here instead of handing delegate an unscoped writer."""
    rc = oc.main(
        [
            "--repo-root",
            str(tmp_path),
            "dispatch",
            "--run-id",
            "a1-policy",
            "--task-id",
            "worker-4",
            "--agent",
            "codex",
            "--mode",
            mode,
            "--worktree",
            "--prompt",
            "Do the worker task.",
        ]
    )

    assert rc == 2
    assert "requires --owned-path" in json.loads(capsys.readouterr().out)["error"]
    assert not (oc.runs_dir(tmp_path) / "prompts").exists()
    assert not oc.run_state_path(tmp_path, "a1-policy").exists()


def test_run_history_reads_archived_task_and_its_moved_result(tmp_path: Path, capsys):
    """#8625: run files name tasks by id, so archived records stay in run history."""
    task_dir = oc.tasks_dir(tmp_path)
    archive = task_dir / "archive"
    archive.mkdir(parents=True)
    oc.write_json_atomic(
        archive / "old-worker.json",
        {
            "task_id": "old-worker",
            "agent": "codex",
            "status": "done",
            "started_at": "2026-06-01T10:00:00Z",
            "result_file": str(task_dir / "old-worker.result"),
        },
    )
    (archive / "old-worker.result").write_text("Archived summary.", encoding="utf-8")
    oc.record_task(tmp_path, "old-run", task_id="old-worker", agent="codex")

    rc = oc.main(
        ["--repo-root", str(tmp_path), "inbox", "--run-id", "old-run", "--include-results", "--format", "json"]
    )
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["missing"] == []
    assert payload["history_scope"] == "hot+archive"
    assert payload["tasks"][0]["status"] == "done"
    assert payload["tasks"][0]["result_file"] == str(archive / "old-worker.result")
    assert payload["tasks"][0]["result_excerpt"] == "Archived summary."


def test_recent_inbox_declares_hot_only_history(tmp_path: Path, capsys):
    _write_task(tmp_path, "hot-worker", {"agent": "codex", "status": "done", "started_at": "2026-06-06T10:00:00Z"})
    archive = oc.tasks_dir(tmp_path) / "archive"
    oc.write_json_atomic(
        archive / "old-worker.json",
        {"task_id": "old-worker", "status": "done", "started_at": "2026-06-07T10:00:00Z"},
    )

    rc = oc.main(["--repo-root", str(tmp_path), "inbox", "--recent", "5", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert payload["history_scope"] == "hot"
    assert [task["task_id"] for task in payload["tasks"]] == ["hot-worker"]


@pytest.mark.parametrize("seat,provider", [("gemini", "agy"), ("grok", "grok"), ("deepseek", "opencode")])
@pytest.mark.parametrize("base", ["main", "origin/main", "topic/repair", ""])
@pytest.mark.parametrize("watchdogs", [None, (0, 0), (3600, 180), (7, 11)])
def test_v2_launch_flag_parity_and_watchdog_forwarding(tmp_path: Path, capsys, monkeypatch, seat, provider, base, watchdogs):
    prompt = tmp_path / "brief.md"
    prompt.write_text("Scoped task.", encoding="utf-8")
    options = shlex.split(
        f"dispatch --run-id parity --task-id worker --agent {seat} --model exact-model --base {shlex.quote(base)} "
        "--effort high --mode workspace-write --worktree --full-checkout --sparse-include curriculum "
        "--owned-path scripts/one.py --dry-run"
    )
    if watchdogs is not None:
        options.extend(["--silence-timeout", str(watchdogs[0]), "--initial-response-timeout", str(watchdogs[1])])
    assert oc.main(["--repo-root", str(tmp_path), *options, "--prompt-file", str(prompt)]) == 0
    command = json.loads(capsys.readouterr().out)["command"]
    parsed = build_dispatch_parser().parse_args(command[4:])
    assert command[:5] == [sys.executable, "-I", "-m", "lu_machinery.dispatch", "dispatch"]
    assert parsed.model == "exact-model"
    assert parsed.agent == provider
    expected_base = "origin/topic/repair" if base == "topic/repair" else "origin/main"
    assert parsed.base == expected_base
    assert parsed.mode == "workspace-write"
    assert parsed.full_checkout is True
    assert parsed.sparse_include == ["curriculum"]
    assert parsed.owned_path == ["scripts/one.py"]
    silence_timeout, initial_response_timeout = watchdogs if watchdogs is not None else (3600, 600)
    assert command[command.index("--silence-timeout") + 1] == str(silence_timeout)
    if watchdogs is None:
        assert "--initial-response-timeout" not in command
    else:
        assert command[command.index("--initial-response-timeout") + 1] == str(initial_response_timeout)
    assert parsed.silence_timeout == silence_timeout
    assert parsed.initial_response_timeout == initial_response_timeout
    calls = []
    monkeypatch.setattr(oc, "run_git", lambda argv, **kw: calls.append((argv, kw)))

    def launch(argv, **kw):
        assert calls[0][0] == ["fetch", "origin", f"refs/heads/{expected_base[7:]}:refs/remotes/{expected_base}"]
        assert calls[0][1]["profile"] == "remote"
        assert calls[0][1]["timeout"] == 30
        return oc.subprocess.CompletedProcess(argv, 0, "started", "")

    monkeypatch.setattr(oc.subprocess, "run", launch)
    options.remove("--dry-run")
    assert oc.main(["--repo-root", str(tmp_path), *options, "--prompt-file", str(prompt)]) == 0
    capsys.readouterr()
    task = oc.load_run_state(tmp_path, "parity")["tasks"][0]
    assert task["agent"] == task["requested_seat"] == seat
    assert task["effective_provider"] == provider

    def failed_fetch(*args, **kwargs):
        raise oc.subprocess.TimeoutExpired("fetch", 30)

    monkeypatch.setattr(oc, "run_git", failed_fetch)
    assert oc.main(["--repo-root", str(tmp_path), *options, "--prompt-file", str(prompt)]) == 2
    assert "worker not dispatched" in capsys.readouterr().out


@pytest.mark.parametrize(
    "option",
    [
        ["--lifecycle-file", "ledger.json"],
        ["--authoring-review-risk", "medium"],
        ["--mode", "danger"],
        *(["--agent", seat] for seat in ("grok-build", "qwen", "kimi")),
    ],
)
def test_v2_gaps_are_forwarded_for_explicit_refusal(tmp_path: Path, option):
    if option[0] == "--agent":
        with pytest.raises(SystemExit) as exc:
            oc.build_parser().parse_args(["dispatch", "--run-id", "gaps", "--task-id", "worker", *option])
        assert exc.value.code == 2
        return
    args = oc.build_parser().parse_args(
        [
            "dispatch",
            "--run-id",
            "gaps",
            "--task-id",
            "worker",
            "--agent",
            "codex",
            "--model",
            "gpt-6.1-sol",
            "--silence-timeout",
            "0",
            "--initial-response-timeout",
            "0",
            *option,
        ]
    )
    command = oc.build_dispatch_command(args, tmp_path / "brief.md")
    assert option[0] in command
    with pytest.raises(SystemExit) as exc:
        build_dispatch_parser().parse_args(command[4:])
    assert exc.value.code == 2


# --- coordinator context handoff (#2952) ----------------------------------------------------------------------------

TURN, NONCE = "turn-fixture", "a" * 32
THREAD = "019b2f00-1111-7222-8333-444455556666"
COORDINATORS = [("codex", "gpt-6.2-sol"), ("claude", "claude-opus-5-5"), ("agy", "gemini-4-neon-high")]


@pytest.fixture
def turn(tmp_path: Path, monkeypatch):
    """Write a running turn whose native session, in its harness's own shape, measures ``tokens``."""
    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def write(agent: str, model: str, tokens: int, **fields) -> dict:
        at = datetime.now(UTC).isoformat()
        stdout = tasks / "logs" / f"{TURN}.stdout.log"
        if agent == "claude":
            events = [{"type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "timestamp": at,
                       "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                                             "cache_read_input_tokens": tokens - 1000}}}]
        elif agent == "agy":
            events = [{"event": "init", "conversation_id": "c1", "init": {"model": model}},
                      {"event": "step_update", "step_update": {
                          "conversation_id": "c1", "step_index": 1, "state": "DONE", "step_type": "agent_response",
                          "usage": {"input_tokens": 1000, "output_tokens": 5, "thinking_tokens": 1,
                                    "cache_read_tokens": tokens - 1000, "total_tokens": 1005}}}]
        else:
            events = [{"type": "thread.started", "thread_id": THREAD}]
            rollout = tmp_path / "home/.codex/sessions/2026/12/18" / f"rollout-2026-12-18T00-00-00-{THREAD}.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text("".join(json.dumps(row) + "\n" for row in [
                {"type": "session_meta", "payload": {"id": THREAD}},
                {"type": "event_msg", "timestamp": at, "payload": {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": tokens}, "model_context_window": 500_000,
                    "total_token_usage": {"input_tokens": 310_000_000}}}}]))
        stdout.write_text("".join(json.dumps(row) + "\n" for row in events))
        record = {"schema_version": 2, "task_id": TURN, "run_nonce": NONCE, "agent": agent, "model": model,
                  "status": "running", "mode": "workspace-write", "orchestrator": {"stream": "epic:11254"},
                  "log_paths": {"stdout": str(stdout)}, "turn_lease": {"lease": {"fencing_token": 7}}, **fields}
        oc.write_json_atomic(tasks / f"{TURN}.json", record)
        return record

    return write


def _child(task_id: str, status: str, **fields) -> None:
    oc.write_json_atomic(store.record_path(task_id), {
        "schema_version": 2, "task_id": task_id, "run_nonce": task_id[-1] * 32, "agent": "claude", "status": status,
        "mode": "read-only", "parent_task_id": TURN, "parent_run_nonce": NONCE, "parent_stream": "epic:11254",
        **fields})


def _requests() -> list[Path]:
    return sorted(store.record_path(TURN).with_suffix(".artifacts").glob("*"))


def _check(capsys) -> dict:
    assert oc.main(["coordinator-context", "--task-id", TURN, "--run-nonce", NONCE]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(("agent", "model"), COORDINATORS)
def test_only_a_crossing_requests_a_handoff_and_repeats_return_the_same_one(turn, capsys, agent, model):
    """Defect class: a nearby smaller context requests a handoff, or a repeated crossing requests a second one."""
    turn(agent, model, 199_999)
    below = _check(capsys)
    assert (below["action"], below["context"], below["context_tokens"]) == ("continue", "below_boundary", 199_999)
    assert _requests() == []

    turn(agent, model, 200_000)
    first = _check(capsys)
    assert (first["action"], first["duplicate"], first["request"]["context_tokens"]) == ("handoff", False, 200_000)
    turn(agent, model, 230_000)
    record = store.record_path(TURN).read_bytes()
    again = _check(capsys)
    assert (again["action"], again["duplicate"], again["request"]) == ("handoff", True, first["request"])
    assert len(_requests()) == 1
    # The check never edits the turn's record, so its fenced lease envelope and status are untouched.
    assert store.record_path(TURN).read_bytes() == record


def test_concurrent_crossings_publish_one_request(turn):
    """Defect class: two checks racing on one crossing each publish a request."""
    turn("claude", "claude-opus-5-5", 210_000)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: coordinator_handoff.check(TURN, NONCE), range(8)))
    assert [row["duplicate"] for row in results].count(False) == 1
    assert len({json.dumps(row["request"], sort_keys=True) for row in results}) == 1
    assert len(_requests()) == 1


def test_the_request_keeps_active_wait_handles_and_settled_evidence(turn, capsys, monkeypatch):
    """Defect class: a handoff drops a running child's wait handle or a settled child's verification evidence."""
    turn("codex", "gpt-6.2-sol", 425_043)
    _child("child-1", "running")
    _child("child-2", "done", result_sha256="b" * 64, finished_at="2026-12-18T00:00:00Z", launch_mode="scope",
           launch_unit="lu-worker-child-2", pid=2**22 + 1, process_start="boot:1")
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)  # its processes are proven gone
    request = _check(capsys)["request"]
    assert request["active_children"] == [{"task_id": "child-1", "run_nonce": "1" * 32, "status": "running"}]
    assert request["settled_children"] == [{
        "task_id": "child-2", "run_nonce": "2" * 32, "status": "done", "result_sha256": "b" * 64,
        "finished_at": "2026-12-18T00:00:00Z"}]


@pytest.mark.parametrize("retry", ["running", "done"])
def test_a_relaunched_child_keeps_each_run_apart(turn, capsys, monkeypatch, retry):
    """Defect class: a child's superseded run is handed on as active, or its old nonce refuses the request."""
    turn("codex", "gpt-6.2-sol", 425_043)
    _child("child-1", "crashed", returncode_reason=ORPHANED_HOLD_REASON, pid=None)
    store.archive_superseded(store.record_path("child-1"))
    settled = {"launch_mode": "scope", "launch_unit": "lu-worker-child-1", "pid": 2**22 + 1, "process_start": "boot:1"}
    _child("child-1", retry, **{"run_nonce": "c" * 32, **(settled if retry == "done" else {})})
    monkeypatch.setattr(worker, "_provider_alive", lambda _record: False)  # its processes are proven gone
    request = _check(capsys)["request"]
    old = {"task_id": "child-1", "run_nonce": "1" * 32, "status": "crashed"}
    new = {"task_id": "child-1", "run_nonce": "c" * 32, "status": retry}
    assert request["active_children"] == ([new] if retry == "running" else [])
    assert sorted(request["settled_children"], key=lambda row: row["run_nonce"]) == ([old] if retry == "running" else [old, new])


def test_an_unproven_child_defers_the_request_until_it_is_proven(turn, capsys):
    """Defect class: the one request is spent while a child has not started, so the successor never learns of it."""
    turn("claude", "claude-opus-5-5", 210_000)
    _child("child-1", "spawning")
    deferred = _check(capsys)
    assert (deferred["action"], deferred["reason"], _requests()) == ("continue", "child_state_unproven", [])
    _child("child-1", "running")
    assert _check(capsys)["request"]["active_children"][0]["task_id"] == "child-1"


@pytest.mark.parametrize(("agent", "model"), COORDINATORS)
def test_unavailable_telemetry_is_unknown_and_requests_nothing(turn, capsys, agent, model):
    """Defect class: a turn whose session file is missing reads as zero, or is handed off without a measurement."""
    record = turn(agent, model, 425_043)
    Path(record["log_paths"]["stdout"]).unlink()
    decision = _check(capsys)
    assert (decision["action"], decision["context"], _requests()) == ("continue", "unknown", [])
    assert decision["reason"] in {"transcript_unavailable", "ambiguous_session"}
    assert "context_tokens" not in decision


@pytest.mark.parametrize(("fields", "action", "reason"), [
    ({"status": "done"}, "none", "turn_not_running"),
    ({"settling_at": "2026-12-18T00:00:00Z"}, "none", "turn_not_running"),
    ({store.HANDOFF_RECEIPT_KEY: {}}, "none", "handoff_receipt_recorded"),
    ({"resolved_model": "gpt-6.3-astra"}, "continue", "no_coordinator_profile"),
])
def test_a_finished_receipted_or_unbound_turn_requests_nothing(turn, capsys, fields, action, reason):
    """Defect class: a turn that already ended, or a model with its own context policy, is handed off again."""
    turn("codex", "gpt-6.2-sol", 425_043, **fields)
    decision = _check(capsys)
    assert (decision["action"], decision["reason"], _requests()) == (action, reason, [])


def test_an_ordinary_worker_and_a_damaged_request_are_refused(turn, capsys):
    """Defect class: a worker is held to the coordinator boundary, or a damaged request is silently replaced."""
    record = turn("claude", "claude-opus-5-5", 425_043)
    path = coordinator_handoff.request_path(TURN, NONCE)
    path.parent.mkdir()
    path.write_text("{")
    args = ["coordinator-context", "--task-id", TURN, "--run-nonce", NONCE]
    assert oc.main(args) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "coordinator_handoff_request_invalid"}
    assert path.read_text() == "{"
    del record["orchestrator"]
    oc.write_json_atomic(store.record_path(TURN), record)
    assert oc.main(args) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "not_a_coordinator_turn"}

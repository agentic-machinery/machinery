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
COORDINATORS = [
    ("codex", "gpt-6.2-sol", 460_000, 470_000),
    ("claude", "claude-opus-5-5", 380_000, 390_000),
    ("agy", "gemini-4-neon-high", 400_000, 460_000),
]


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


@pytest.mark.parametrize(("agent", "model", "boundary", "hard_ceiling"), COORDINATORS)
def test_only_a_crossing_requests_a_handoff_and_repeats_return_the_same_one(
    turn, capsys, agent, model, boundary, hard_ceiling
):
    """Defect class: a nearby smaller context requests a handoff, or a repeated crossing requests a second one."""
    if boundary > 205_000:
        turn(agent, model, 205_000)
        mid_below = _check(capsys)
        assert (mid_below["action"], mid_below["context"], mid_below["context_tokens"]) == (
            "continue", "below_boundary", 205_000,
        )
        assert _requests() == []

    turn(agent, model, boundary - 1)
    below = _check(capsys)
    assert (below["action"], below["context"], below["context_tokens"]) == ("continue", "below_boundary", boundary - 1)
    assert _requests() == []

    turn(agent, model, boundary)
    first = _check(capsys)
    assert (first["action"], first["duplicate"], first["request"]["context_tokens"]) == ("handoff", False, boundary)
    assert (first["request"]["boundary_tokens"], first["request"]["hard_tokens"]) == (boundary, hard_ceiling)
    turn(agent, model, boundary + 30_000)
    record = store.record_path(TURN).read_bytes()
    again = _check(capsys)
    assert (again["action"], again["duplicate"], again["request"]) == ("handoff", True, first["request"])
    assert len(_requests()) == 1
    # The check never edits the turn's record, so its fenced lease envelope and status are untouched.
    assert store.record_path(TURN).read_bytes() == record


def test_concurrent_crossings_publish_one_request(turn):
    """Defect class: two checks racing on one crossing each publish a request."""
    turn("claude", "claude-opus-5-5", 610_000)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: coordinator_handoff.check(TURN, NONCE), range(8)))
    assert [row["duplicate"] for row in results].count(False) == 1
    assert len({json.dumps(row["request"], sort_keys=True) for row in results}) == 1
    assert len(_requests()) == 1


def test_the_request_keeps_active_wait_handles_and_settled_evidence(turn, capsys, monkeypatch):
    """Defect class: a handoff drops a running child's wait handle or a settled child's verification evidence."""
    turn("codex", "gpt-6.2-sol", 465_043)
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
    turn("codex", "gpt-6.2-sol", 465_043)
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


def test_an_unproven_child_records_unproven_metadata_and_still_publishes_handoff(turn, capsys):
    """Defect class (F2): an unproven child suppresses handoff at the boundary or gets dropped from the request (#2952)."""
    turn("claude", "claude-opus-5-5", 610_000)
    _child("child-1", "spawning")
    first = _check(capsys)
    assert (first["action"], first["duplicate"], len(_requests())) == ("handoff", False, 1)
    assert first["request"]["active_children"] == []
    assert first["request"]["unproven_children"] == [
        {"task_id": "child-1", "run_nonce": "1" * 32, "status": "spawning", "reason": "not_started"}
    ]
    # Repeating the check returns the same durable request without mutating it.
    assert _check(capsys)["request"] == first["request"]


@pytest.mark.parametrize("case", ["spawning", "damaged_record", "unknown_liveness"])
def test_unproven_child_never_disables_dispatch_refusal_handoff_or_hard_ceiling(turn, tmp_path: Path, case: str):
    """Defect class (F2): spawning, damaged-record, or unknown-liveness child turns off dispatch gate and backstop (#2952)."""
    plane_root = tmp_path / f"plane-{case}"
    plane_root.mkdir()
    now = datetime.now(UTC).timestamp()

    # Cross at 605K (native_claude token safety net 600K) with a live running child alongside the unproven child entry.
    turn("claude", "claude-opus-5-5", 605_000)
    _child("child-running", "running")
    if case == "spawning":
        _child("child-unproven", "spawning")
    elif case == "damaged_record":
        store.record_path("child-damaged").write_text("{corrupt", encoding="utf-8")
    else:
        # Crashed child with no launch/liveness evidence -> _terminal_child_unsettled_state returns "unknown".
        _child("child-unproven", "crashed", pid=None)

    # (a) child_dispatch_refusal MUST refuse new dispatches at 605K (even with publish=False dry-run first).
    dry_refusal = coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now, publish=False, notify=False)
    assert dry_refusal is not None and "coordinator_handoff_required" in dry_refusal
    assert _requests() == []

    # (b) enforce_running_turn publishes context-handoff-<nonce>.json recording the unproven child + sends notice.
    first = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert first["action"] == "handoff" and first["duplicate"] is False
    assert first["notification"]["delivered"] is True
    req_path = coordinator_handoff.request_path(TURN, NONCE)
    assert req_path.is_file()
    published = json.loads(req_path.read_text(encoding="utf-8"))
    assert published["active_children"] == [{"task_id": "child-running", "run_nonce": "g" * 32, "status": "running"}]
    assert len(published["unproven_children"]) == 1
    entry = published["unproven_children"][0]
    if case == "spawning":
        assert (entry["task_id"], entry["status"], entry["reason"]) == ("child-unproven", "spawning", "not_started")
    elif case == "damaged_record":
        assert (entry["record"], entry["status"], entry["reason"]) == ("child-damaged.json", None, "record_unreadable")
    else:
        assert (entry["task_id"], entry["status"], entry["reason"]) == ("child-unproven", "crashed", "liveness_unproven")

    # Real child_dispatch_refusal also stays refused against the published request.
    refusal = coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now + 10.0, plane_root=plane_root)
    assert refusal is not None and "coordinator_handoff_required" in refusal

    # (c) Hard ceiling at 665K AND grace timeout at +601s both fire cleanly without killing/modifying children.
    turn("claude", "claude-opus-5-5", 665_000)
    ceiling = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 60.0, plane_root=plane_root)
    assert ceiling["action"] == "terminate" and ceiling["terminate_reason"] == "coordinator_handoff_hard_ceiling"

    turn("claude", "claude-opus-5-5", 610_000)
    grace = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 601.0, plane_root=plane_root)
    assert grace["action"] == "terminate" and grace["terminate_reason"] == "coordinator_handoff_grace_timeout"

    # Running and unproven child records remain completely untouched.
    assert store.read("child-running")["status"] == "running"
    if case == "spawning":
        assert store.read("child-unproven")["status"] == "spawning"
    elif case == "damaged_record":
        assert store.record_path("child-damaged").read_text(encoding="utf-8") == "{corrupt"
    else:
        assert store.read("child-unproven")["status"] == "crashed"


@pytest.mark.parametrize(("agent", "model", "_boundary", "_hard_ceiling"), COORDINATORS)
def test_unavailable_telemetry_is_unknown_and_requests_nothing(turn, capsys, agent, model, _boundary, _hard_ceiling):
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
    turn("codex", "gpt-6.2-sol", 465_043, **fields)
    decision = _check(capsys)
    assert (decision["action"], decision["reason"], _requests()) == (action, reason, [])


@pytest.mark.parametrize(("agent", "model", "boundary"), [row[:3] for row in COORDINATORS])
def test_a_turn_whose_model_is_not_attested_yet_keeps_its_boundary_and_percentage(turn, capsys, agent, model, boundary):
    """Defect class: the pending attestation's text "unknown" is taken as a model id, so a running coordinator has no
    profile, no percentage and no handoff boundary (turn-kd-opus3 reached 638K tokens)."""
    pending = {"resolved_model": "unknown", "resolved_model_known": False, "resolved_model_source": "pending"}
    record = turn(agent, model, boundary, **pending)
    assert coordinator_handoff.turn_context_percent(record) == (
        38.0 if agent == "claude" else 92.0 if agent == "codex" else 40.0
    )
    assert _check(capsys)["action"] == "handoff"


@pytest.mark.parametrize(("agent", "model"), [row[:2] for row in COORDINATORS if row[0] != "agy"])
def test_a_coordinator_waiting_on_a_long_tool_call_still_reports_its_context(turn, agent, model):
    """Defect class: a turn that waits over five minutes for its workers reads as unknown although nothing changed."""
    record = turn(agent, model, 100_000)
    later = datetime.now(UTC).timestamp() + 3600.0
    assert coordinator_handoff.turn_context_percent(record, now=later) == (20.0 if agent == "codex" else 10.0)
    assert coordinator_handoff.check(TURN, NONCE, now=later)["context"] == "below_boundary"


def test_a_context_unknown_for_five_minutes_alerts_the_cto_once_per_spell(turn, tmp_path: Path, monkeypatch):
    """Defect class: a coordinator whose context cannot be read runs past its boundary and nobody is told."""
    from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, AuthorityService

    plane_root = tmp_path / "plane-unknown"
    plane_root.mkdir()
    monkeypatch.setattr(coordinator_handoff, "_unknown_since", {})
    record = turn("claude", "claude-opus-5-6", 100_000)
    stdout = Path(record["log_paths"]["stdout"])
    readable, now = stdout.read_bytes(), datetime.now(UTC).timestamp()

    def enforce(after: float, root: Path = plane_root) -> dict | None:
        decision = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + after, plane_root=root)
        assert decision["action"] == "continue"
        return decision.get("alert")

    stdout.write_bytes(b"")
    assert enforce(0.0) is None and enforce(299.0) is None
    (checkout := tmp_path / "checkout" / ".git").mkdir(parents=True)
    assert enforce(300.0, checkout.parent) is None  # refused as a plane root: an undelivered alert is tried again
    alert = enforce(315.0)
    assert alert is not None and (alert["reason"], alert["unknown_seconds"]) == ("no_sample", 315)
    assert enforce(330.0) is None
    # A reading ends the spell; the next one gets its own five minutes and its own alert.
    stdout.write_bytes(readable)
    assert enforce(345.0) is None
    stdout.write_bytes(b"")
    assert enforce(360.0) is None and enforce(659.0) is None and enforce(660.0) is not None

    # A turn placed on a peer keeps its session there: main reads nothing, and that is no alert.
    store.replace({**store.read(TURN), "placement": {"server": "peer-a"}})
    monkeypatch.setattr(coordinator_handoff, "_unknown_since", {})
    assert enforce(700.0) is None and enforce(7000.0) is None

    with AuthorityService(root=plane_root) as service:
        rows = service._conn.execute("SELECT recipient FROM authority_deliveries").fetchall()
    assert [row["recipient"] for row in rows] == [DURABLE_CTO_RECIPIENT] * 2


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


def test_agy_stale_stdout_falls_back_to_native_transcript_across_waits_and_preserves_stdout_stale_fail_closed(
    turn, tmp_path: Path, monkeypatch
):
    """Defect class: AGY stdout stops flushing mid-turn or a waiting AGY turn's native transcript expires as stale_sample (#2952, #3494)."""
    import os

    now = 1_797_600_000.0
    cid = "de400f7f-1b7d-480c-87f0-9e24ca1ba3fd"
    record = turn("agy", "gemini-4-neon-high", 350_000)
    stdout = Path(record["log_paths"]["stdout"])
    stdout.write_text(
        json.dumps({"event": "init", "conversation_id": cid, "init": {"model": "gemini-4-neon-high"}})
        + "\n"
        + json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid, "step_index": 1, "state": "DONE", "step_type": "agent_response",
                "usage": {"input_tokens": 1_000, "output_tokens": 5, "thinking_tokens": 1,
                          "cache_read_tokens": 349_000, "total_tokens": 1_005},
            },
        })
        + "\n",
        encoding="utf-8",
    )
    # Simulate stdout.log stopping flush 11 minutes ago while the turn stayed active.
    os.utime(stdout, (now - 660.0, now - 660.0))

    # Without transcript.jsonl, stale stdout.log still fails closed as stale_sample.
    stale_only = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (stale_only["action"], stale_only["context"], stale_only["reason"]) == ("continue", "unknown", "stale_sample")

    # With live transcript.jsonl updated 5s ago at 405K tokens, check() reads exact occupancy and triggers handoff.
    tx = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    fresh_iso = datetime.fromtimestamp(now - 5.0, UTC).isoformat().replace("+00:00", "Z")
    tx.write_text(
        json.dumps({
            "step_index": 40, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": fresh_iso, "input_tokens": 5_000, "cache_read_tokens": 400_000,
        }) + "\n",
        encoding="utf-8",
    )
    # Also verify projected account-b namespace resolution works when default_state_projected() is True.
    record_b = {**record, "agy_account": "b"}
    oc.write_json_atomic(store.record_path(TURN), record_b)
    monkeypatch.setattr(coordinator_handoff, "default_state_projected", lambda: True)
    crossed = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (crossed["action"], crossed["duplicate"], crossed["request"]["context_tokens"]) == ("handoff", False, 405_000)

    # A waiting AGY coordinator turn's native transcript.jsonl (>300s old created_at during a 10-minute timer
    # or dispatch wait) keeps its true reading instead of firing stale_sample, enforcing the handoff boundary
    # and avoiding spurious context_unknown alerts (#3494).
    coordinator_handoff.request_path(TURN, NONCE).unlink()
    waiting_iso = datetime.fromtimestamp(now - 615.0, UTC).isoformat().replace("+00:00", "Z")
    tx.write_text(
        json.dumps({
            "step_index": 40, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": waiting_iso, "input_tokens": 5_000, "cache_read_tokens": 400_000,
        }) + "\n",
        encoding="utf-8",
    )
    waiting_tx = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (waiting_tx["action"], waiting_tx.get("duplicate"), waiting_tx.get("reason")) == ("handoff", False, None)
    assert waiting_tx["request"]["context_tokens"] == 405_000

    # Below the 400K boundary, a waiting AGY turn's native transcript stays readable across the alert window.
    coordinator_handoff.request_path(TURN, NONCE).unlink()
    tx.write_text(
        json.dumps({
            "step_index": 41, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "created_at": waiting_iso, "input_tokens": 3_000, "cache_read_tokens": 322_000,
        }) + "\n",
        encoding="utf-8",
    )
    below_wait = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, notify=True, plane_root=tmp_path)
    below_later = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 310.0, notify=True, plane_root=tmp_path)
    assert (below_wait["action"], below_wait["context"], below_wait["context_tokens"]) == ("continue", "below_boundary", 325_000)
    assert "alert" not in below_wait and "alert" not in below_later
    assert coordinator_handoff.turn_context_percent(record_b, now=now + 310.0) == 32.5

    # Missing or future created_at in transcript.jsonl still fails closed as undated_sample.
    tx.write_text(
        json.dumps({
            "step_index": 42, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
            "input_tokens": 5_000, "cache_read_tokens": 400_000,
        }) + "\n",
        encoding="utf-8",
    )
    undated_tx = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (undated_tx["action"], undated_tx["context"], undated_tx["reason"]) == ("continue", "unknown", "undated_sample")

    # Conflicting conversation_id between stdout init and provider log fails closed as ambiguous_session.
    provider_log = tmp_path / "tasks" / f"{TURN}.log"
    provider_log.write_text("Created conversation 11111111-2222-3333-4444-555555555555\n", encoding="utf-8")
    oc.write_json_atomic(store.record_path(TURN), {**record_b, "log_paths": {"stdout": str(stdout), "provider": str(provider_log)}})
    conflict = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (conflict["action"], conflict["context"], conflict["reason"]) == ("continue", "unknown", "ambiguous_session")


def test_agy_real_recorded_transcript_fixture_falls_back_to_stdout_at_405k_and_refuses_symlinks(
    turn, tmp_path: Path
):
    """Defect class (F1, F4): real AGY transcript without token fields masks fresh 405K stdout as ambiguous_sample, or symlinked transcript is followed (#2952)."""
    import os

    now = 1_797_600_000.0
    cid = "de400f7f-1b7d-480c-87f0-9e24ca1ba3fd"
    record = turn("agy", "gemini-4-neon-high", 405_000)
    stdout = Path(record["log_paths"]["stdout"])
    stdout.write_text(
        json.dumps({"event": "init", "conversation_id": cid, "init": {"model": "gemini-4-neon-high"}})
        + "\n"
        + json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid, "step_index": 5, "state": "DONE", "step_type": "agent_response",
                "usage": {"input_tokens": 5_000, "output_tokens": 120, "thinking_tokens": 40,
                          "cache_read_tokens": 400_000, "total_tokens": 405_160},
            },
        })
        + "\n",
        encoding="utf-8",
    )
    os.utime(stdout, (now - 5.0, now - 5.0))

    # Install a real recorded AGY transcript fixture (no input_tokens/cache_read_tokens keys).
    fixture_src = Path(__file__).resolve().parents[1] / "fixtures" / "agy" / "verify_words_transcript.jsonl"
    tx = tmp_path / "home" / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_bytes(fixture_src.read_bytes())

    reading = coordinator_handoff.turn_occupancy(record, now=now)
    assert (reading.tokens, reading.reason) == (405_000, None)
    crossed = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (crossed["action"], crossed["duplicate"], crossed["request"]["context_tokens"]) == ("handoff", False, 405_000)

    # When stdout.log is genuinely stale (>300s) and transcript has no token fields, stay fail-closed stale_sample.
    coordinator_handoff.request_path(TURN, NONCE).unlink()
    os.utime(stdout, (now - 360.0, now - 360.0))
    stale = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (stale["action"], stale["context"], stale["reason"]) == ("continue", "unknown", "stale_sample")

    # Restore fresh stdout, then replace transcript.jsonl with a symlink -> MUST fail closed as transcript_unavailable.
    os.utime(stdout, (now - 5.0, now - 5.0))
    outside = tmp_path / "outside-tx.jsonl"
    outside.write_bytes(fixture_src.read_bytes())
    tx.unlink()
    tx.symlink_to(outside)
    symlinked = coordinator_handoff.turn_occupancy(record, now=now)
    assert (symlinked.tokens, symlinked.reason) == (None, "transcript_unavailable")
    symlink_check = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (symlink_check["action"], symlink_check["context"], symlink_check["reason"]) == (
        "continue", "unknown", "transcript_unavailable",
    )


def test_notify_handoff_delivers_single_idempotent_message_and_fails_open(turn, tmp_path: Path):
    """Defect class: handoff notification duplicates on repeat checks or delivery outage drops the durable request (#2952)."""
    from lu_machinery.fleet_comms.authority import AuthorityService, pending_delivery_snapshot

    turn("claude", "claude-opus-5-5", 605_000)
    plane_root = tmp_path / "fleet_plane"
    plane_root.mkdir()
    decision = coordinator_handoff.check(TURN, NONCE)
    assert decision["action"] == "handoff" and not decision["duplicate"]

    first = coordinator_handoff.notify_handoff(decision["request"], plane_root=plane_root)
    second = coordinator_handoff.notify_handoff(decision["request"], plane_root=plane_root)
    assert first["delivered"] is True
    assert second["delivered"] is True
    assert first["idempotency_key"] == f"coordinator-handoff:{TURN}:{NONCE}"
    assert first["message_id"] == second["message_id"]
    snap = pending_delivery_snapshot(TURN, root=plane_root, limit=10)
    assert snap["count"] == 1 and snap["ids"] == [first["message_id"]]
    with AuthorityService(root=plane_root) as service:
        body = json.loads(service.read_message_body(first["message_id"]))
    assert body["action"] == "handoff" and body["urgent"] is True
    assert (body["boundary_tokens"], body["hard_tokens"]) == (380_000, 390_000)

    # Delivery failure (invalid plane root) fails open and leaves the durable request file untouched.
    bad_root = tmp_path / "git_checkout"
    (bad_root / ".git").mkdir(parents=True)
    failed = coordinator_handoff.notify_handoff(decision["request"], plane_root=bad_root)
    assert failed["delivered"] is False
    assert coordinator_handoff.request_path(TURN, NONCE).is_file()


def test_notify_handoff_delivers_to_both_task_id_and_distinct_slot_with_dedup(turn, tmp_path: Path):
    """Defect class (F3): urgent handoff notice only reaches <task_id>, never $SESSION_HANDOFF_AGENT slot (#2952)."""
    from lu_machinery.fleet_comms.authority import AuthorityService, pending_delivery_snapshot

    # Turn bound to distinct registered slot recipient (gemini-infra).
    turn("agy", "gemini-4-neon-high", 405_000, session_handoff_agent="gemini-infra")
    plane_root = tmp_path / "fleet_plane_dual"
    plane_root.mkdir()
    decision = coordinator_handoff.check(TURN, NONCE)
    assert decision["action"] == "handoff" and not decision["duplicate"]
    assert decision["request"]["handoff_recipient"] == "gemini-infra"

    first = coordinator_handoff.notify_handoff(decision["request"], plane_root=plane_root)
    second = coordinator_handoff.notify_handoff(decision["request"], plane_root=plane_root)
    assert first["delivered"] is True and second["delivered"] is True
    assert first["recipients"] == [TURN, "gemini-infra"]
    assert first["deliveries"][TURN]["delivered"] is True
    assert first["deliveries"]["gemini-infra"]["delivered"] is True
    assert first["deliveries"][TURN]["idempotency_key"] == f"coordinator-handoff:{TURN}:{NONCE}"
    assert first["deliveries"]["gemini-infra"]["idempotency_key"] == f"coordinator-handoff:{TURN}:{NONCE}:gemini-infra"
    assert first["deliveries"][TURN]["message_id"] == second["deliveries"][TURN]["message_id"]
    assert first["deliveries"]["gemini-infra"]["message_id"] == second["deliveries"]["gemini-infra"]["message_id"]

    # Both <task_id> and <slot> have exactly 1 pending urgent message (no duplicate on replay).
    task_snap = pending_delivery_snapshot(TURN, root=plane_root, limit=10)
    slot_snap = pending_delivery_snapshot("gemini-infra", root=plane_root, limit=10)
    assert task_snap["count"] == 1 and task_snap["ids"] == [first["deliveries"][TURN]["message_id"]]
    assert slot_snap["count"] == 1 and slot_snap["ids"] == [first["deliveries"]["gemini-infra"]["message_id"]]
    with AuthorityService(root=plane_root) as service:
        slot_body = json.loads(service.read_message_body(slot_snap["ids"][0]))
    assert slot_body["action"] == "handoff" and slot_body["urgent"] is True
    assert slot_body["recipients"] == [TURN, "gemini-infra"]

    # When slot equals task_id, deduplicate to a single recipient and single delivery.
    plane_same = tmp_path / "fleet_plane_same"
    plane_same.mkdir()
    same_req = {**decision["request"], "handoff_recipient": TURN}
    same_res = coordinator_handoff.notify_handoff(same_req, plane_root=plane_same)
    assert same_res["delivered"] is True
    assert same_res["recipients"] == [TURN]
    assert list(same_res["deliveries"].keys()) == [TURN]
    assert pending_delivery_snapshot(TURN, root=plane_same, limit=10)["count"] == 1

    # An unregistered synthetic slot recipient fails open per-recipient without blocking <task_id> delivery.
    plane_partial = tmp_path / "fleet_plane_partial"
    plane_partial.mkdir()
    bad_slot_req = {**decision["request"], "handoff_recipient": "no-such-slot-999"}
    partial_res = coordinator_handoff.notify_handoff(bad_slot_req, plane_root=plane_partial)
    assert partial_res["delivered"] is True
    assert partial_res["deliveries"][TURN]["delivered"] is True
    assert partial_res["deliveries"]["no-such-slot-999"]["delivered"] is False
    assert pending_delivery_snapshot(TURN, root=plane_partial, limit=10)["count"] == 1


@pytest.mark.parametrize(("agent", "model", "boundary", "hard_ceiling"), COORDINATORS)
def test_enforce_running_turn_grace_window_hard_ceiling_and_receipt_exemption(
    turn, tmp_path: Path, agent, model, boundary, hard_ceiling
):
    """Defect class: runaway coordinator past its profile boundary is never terminated, or a receipted/unknown turn is killed (#2952)."""
    plane_root = tmp_path / f"plane-{agent}"
    plane_root.mkdir()
    now = datetime.now(UTC).timestamp()

    # Below threshold: no request, no notification, no termination (399,999 for Claude/AGY; 199,999 for Codex).
    turn(agent, model, boundary - 1)
    below = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert below["action"] == "continue" and _requests() == []

    # First crossing at boundary + 5K (405K for Claude/AGY; 205K for Codex): publishes request + delivers 1 notice.
    turn(agent, model, boundary + 5_000)
    first = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert first["action"] == "handoff" and first["duplicate"] is False
    assert first["notification"]["delivered"] is True
    assert (first["request"]["boundary_tokens"], first["request"]["hard_tokens"]) == (boundary, hard_ceiling)

    # Repeat check inside grace window and below hard ceiling: continues waiting, no second notification.
    turn(agent, model, boundary + (hard_ceiling - boundary) // 2)
    mid = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 120.0, plane_root=plane_root)
    assert mid["action"] == "handoff" and mid["duplicate"] is True and "notification" not in mid

    # Hard ceiling (660K for Claude, 460K for AGY, 470K for Codex) reached after prior handoff request -> terminates cleanly.
    turn(agent, model, hard_ceiling)
    ceiling = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 130.0, plane_root=plane_root)
    assert ceiling["action"] == "terminate"
    assert ceiling["terminate_reason"] == "coordinator_handoff_hard_ceiling"
    assert str(hard_ceiling) in ceiling["diagnostic"]

    # Grace window elapsed (600s) even if occupancy dropped below ceiling -> terminates cleanly.
    turn(agent, model, hard_ceiling - 1_000)
    grace = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 601.0, plane_root=plane_root)
    assert grace["action"] == "terminate"
    assert grace["terminate_reason"] == "coordinator_handoff_grace_timeout"

    # Once handoff_receipt is recorded, enforcement NEVER terminates the closing turn.
    turn(agent, model, hard_ceiling + 5_000, **{store.HANDOFF_RECEIPT_KEY: {"outcome": "handoff"}})
    receipted = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 900.0, plane_root=plane_root)
    assert (receipted["action"], receipted["reason"]) == ("none", "handoff_receipt_recorded")

    # Single-step jump directly past hard ceiling publishes request without instant-killing
    # until either context grows further or grace expires.
    coordinator_handoff.request_path(TURN, NONCE).unlink()
    turn(agent, model, hard_ceiling + 5_000)
    jump = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, notify=False)
    assert jump["action"] == "handoff" and jump["duplicate"] is False
    same_step = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 15.0, notify=False)
    assert same_step["action"] == "handoff" and same_step["duplicate"] is True
    grew_more = coordinator_handoff.enforce_running_turn(
        TURN, NONCE, now=now + 30.0,
        occupancy=coordinator_handoff.ContextOccupancy(hard_ceiling + 8_000, None, now + 29.0),
        notify=False,
    )
    assert grew_more["action"] == "terminate" and grew_more["terminate_reason"] == "coordinator_handoff_hard_ceiling"

    # Unverified telemetry (unknown/stale) never triggers hard ceiling while inside grace window.
    stale_inside_grace = coordinator_handoff.enforce_running_turn(
        TURN, NONCE, now=now + 30.0,
        occupancy=coordinator_handoff.ContextOccupancy(None, "stale_sample", now - 400.0),
        notify=False,
    )
    assert stale_inside_grace["action"] == "handoff"


def test_handoff_limits_reads_only_profile_config_with_no_hard_coded_token_ceiling():
    """Defect class: coordinator_handoff falls back to a hard-coded 260K ceiling when profile config lacks one (#2952)."""
    assert not hasattr(coordinator_handoff, "DEFAULT_HANDOFF_HARD_TOKENS")
    assert coordinator_handoff.handoff_limits(None) == (600, None)
    assert coordinator_handoff.handoff_limits({"coordinator_handoff_tokens": 400_000}) == (600, None)
    assert coordinator_handoff.handoff_limits({
        "coordinator_handoff_tokens": 400_000,
        "coordinator_handoff_hard_tokens": 260_000,
    }) == (600, None)
    assert coordinator_handoff.handoff_limits({
        "coordinator_handoff_tokens": 400_000,
        "coordinator_handoff_grace_seconds": 600,
        "coordinator_handoff_hard_tokens": 460_000,
    }) == (600, 460_000)


def _claude_events(compactions: int, *, tokens: int | None, at: str, sidechain_compactions: int = 0) -> list[dict]:
    events: list[dict] = []
    for idx in range(compactions):
        events.append({
            "type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "timestamp": at,
            "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                                  "cache_read_input_tokens": 499_000}},
        })
        events.append({
            "type": "system", "subtype": "compact_boundary", "session_id": "s1", "timestamp": at,
            "compactMetadata": {"trigger": "auto", "preTokens": 500_000, "postTokens": 60_000},
        })
        if idx < sidechain_compactions:
            events.append({
                "type": "system", "subtype": "compact_boundary", "session_id": "sub1",
                "isSidechain": True, "timestamp": at,
            })
            events.append({
                "type": "system", "subtype": "compact_boundary", "session_id": "sub2",
                "parent_tool_use_id": "toolu_sub", "timestamp": at,
            })
    if tokens is not None:
        events.append({
            "type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "timestamp": at,
            "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                                  "cache_read_input_tokens": tokens - 1000}},
        })
    return events


def test_claude_lead_hands_over_once_after_fourth_compaction_with_grace_receipt_and_refusal(
    turn, tmp_path: Path
):
    """Defect class: Claude lead hands over before 4 compactions, hands over below 330K after 4th compaction, misses 330K/355K or 5th compaction, counts sidechains, or loses grace/receipt/refusal (#3977, #4272)."""
    from lu_machinery.fleet_comms.authority import AuthorityService, pending_delivery_snapshot

    plane_root = tmp_path / "plane-compact4"
    plane_root.mkdir()
    now = datetime.now(UTC).timestamp()
    at = datetime.fromtimestamp(now, UTC).isoformat()
    record = turn("claude", "claude-opus-5-6", 150_000)
    stdout = Path(record["log_paths"]["stdout"])

    # 3 main-thread compactions + sidechain/subagent compactions, right after 3rd compaction and at 370K (> 330K): no handoff.
    for post_tokens in (None, 370_000):
        stdout.write_text(
            "".join(json.dumps(row) + "\n" for row in _claude_events(3, tokens=post_tokens, at=at, sidechain_compactions=2)),
            encoding="utf-8",
        )
        decision = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
        assert (decision["action"], decision["compaction_count"], decision["compactions"]) == (
            "continue", 3, "below_boundary",
        )
        assert _requests() == []
        assert coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now, plane_root=plane_root) is None

    # 4th compaction below 330K (right after compaction and at 329,999): keeps working, no handoff request yet.
    for below_tokens in (None, 329_999):
        stdout.write_text(
            "".join(json.dumps(row) + "\n" for row in _claude_events(4, tokens=below_tokens, at=at, sidechain_compactions=2)),
            encoding="utf-8",
        )
        below = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
        assert (below["action"], below["compaction_count"], below["compactions"], below["boundary_tokens"]) == (
            "continue", 4, "at_boundary", 330_000,
        )
        assert _requests() == []
        assert coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now, plane_root=plane_root) is None

    # 4th compaction at 330K triggers exactly one handoff request with 355K hard limit in this last stretch.
    stdout.write_text(
        "".join(json.dumps(row) + "\n" for row in _claude_events(4, tokens=330_000, at=at)),
        encoding="utf-8",
    )
    first = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert (first["action"], first["duplicate"], first["compaction_count"], first["compactions"]) == (
        "handoff", False, 4, "at_boundary",
    )
    assert first["request"]["trigger"] == "compactions"
    assert (first["request"]["boundary_compactions"], first["request"]["compaction_count"]) == (4, 4)
    assert (first["request"]["boundary_tokens"], first["request"]["hard_tokens"]) == (330_000, 355_000)
    assert first["notification"]["delivered"] is True
    snap = pending_delivery_snapshot(TURN, root=plane_root, limit=10)
    assert snap["count"] == 1
    with AuthorityService(root=plane_root) as service:
        body = json.loads(service.read_message_body(snap["ids"][0]))
    assert (body["trigger"], body["boundary_compactions"], body["compaction_count"]) == ("compactions", 4, 4)

    # Repeat check returns the exact same request with no second notice.
    stdout.write_text(
        "".join(json.dumps(row) + "\n" for row in _claude_events(4, tokens=340_000, at=at)),
        encoding="utf-8",
    )
    again = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 30.0, plane_root=plane_root)
    assert (again["action"], again["duplicate"], again["request"]) == ("handoff", True, first["request"])
    assert "notification" not in again
    assert len(_requests()) == 1

    # Child dispatches are refused with coordinator_handoff_required.
    refusal = coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now + 40.0, plane_root=plane_root)
    assert refusal is not None and "coordinator_handoff_required" in refusal and "4-compaction" in refusal

    # Grace timeout at +601s terminates cleanly; hard ceiling at 355K inside grace stops before a 5th compaction.
    grace = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 601.0, plane_root=plane_root)
    assert grace["action"] == "terminate" and grace["terminate_reason"] == "coordinator_handoff_grace_timeout"
    assert "4 compactions" in grace["diagnostic"]

    stdout.write_text(
        "".join(json.dumps(row) + "\n" for row in _claude_events(4, tokens=355_000, at=at)),
        encoding="utf-8",
    )
    ceiling = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 120.0, plane_root=plane_root)
    assert ceiling["action"] == "terminate" and ceiling["terminate_reason"] == "coordinator_handoff_hard_ceiling"
    assert "355000" in ceiling["diagnostic"]

    # If a 5th compaction happens anyway (with no prior request), the request comes at once even before the next assistant turn.
    coordinator_handoff.request_path(TURN, NONCE).unlink()
    stdout.write_text(
        "".join(json.dumps(row) + "\n" for row in _claude_events(5, tokens=None, at=at)),
        encoding="utf-8",
    )
    fifth = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (fifth["action"], fifth["compaction_count"], fifth["request"]["trigger"]) == ("handoff", 5, "compactions")
    assert (fifth["request"]["boundary_tokens"], fifth["request"]["hard_tokens"]) == (330_000, 355_000)

    # Recording handoff_receipt exempts the closing turn from termination.
    store.replace({**store.read(TURN), store.HANDOFF_RECEIPT_KEY: {"outcome": "handoff"}})
    receipted = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 900.0, plane_root=plane_root)
    assert (receipted["action"], receipted["reason"]) == ("none", "handoff_receipt_recorded")


def test_claude_unreadable_compaction_count_reports_unknown_and_never_counts_as_zero(
    turn, tmp_path: Path, monkeypatch
):
    """Defect class: missing, empty, corrupt, or multi-session Claude stream silently counts compactions as zero (#3977)."""
    plane_root = tmp_path / "plane-unknown-compactions"
    plane_root.mkdir()
    monkeypatch.setattr(coordinator_handoff, "_unknown_since", {})
    now = datetime.now(UTC).timestamp()
    at = datetime.fromtimestamp(now, UTC).isoformat()
    record = turn("claude", "claude-opus-5-6", 200_000)
    stdout = Path(record["log_paths"]["stdout"])

    # Corrupt earlier line before a valid 200K assistant line: context is known, compaction count MUST be unknown (not 0).
    valid_200k = json.dumps({
        "type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "timestamp": at,
        "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                              "cache_read_input_tokens": 199_000}},
    })
    stdout.write_text("{corrupt\n" + valid_200k + "\n", encoding="utf-8")
    corrupt = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert (corrupt["action"], corrupt["context"], corrupt["context_tokens"]) == ("continue", "below_boundary", 200_000)
    assert (corrupt["compactions"], corrupt["compaction_reason"]) == ("unknown", "unreadable_record")
    assert "compaction_count" not in corrupt
    assert _requests() == []
    # Staying unreadable for 5 minutes alerts the CTO because the compaction boundary is blind.
    later = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 315.0, plane_root=plane_root)
    assert later["alert"]["reason"] == "unreadable_record"

    # Even with an unreadable compaction count, crossing the 380K token safety net STILL hands off without fabricating 0.
    valid_380k = json.dumps({
        "type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "timestamp": at,
        "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                              "cache_read_input_tokens": 379_000}},
    })
    stdout.write_text("{corrupt\n" + valid_380k + "\n", encoding="utf-8")
    safety_net = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (safety_net["action"], safety_net["compactions"], safety_net["compaction_reason"]) == (
        "handoff", "unknown", "unreadable_record",
    )
    assert "compaction_count" not in safety_net and "compaction_count" not in safety_net["request"]
    assert safety_net["request"]["trigger"] == "tokens"
    coordinator_handoff.request_path(TURN, NONCE).unlink()

    # Empty file, multi-session stream, and missing file all report unknown (never 0).
    stdout.write_text("", encoding="utf-8")
    empty = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (empty["action"], empty["compactions"], empty["compaction_reason"]) == ("continue", "unknown", "no_sample")
    assert "compaction_count" not in empty

    other_session = json.dumps({
        "type": "assistant", "session_id": "s2", "parent_tool_use_id": None, "timestamp": at,
        "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 998,
                              "cache_read_input_tokens": 199_000}},
    })
    stdout.write_text(valid_200k + "\n" + other_session + "\n", encoding="utf-8")
    multi = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (multi["action"], multi["compactions"], multi["compaction_reason"]) == ("continue", "unknown", "ambiguous_session")
    assert "compaction_count" not in multi

    stdout.unlink()
    missing = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (missing["action"], missing["compactions"], missing["compaction_reason"]) == (
        "continue", "unknown", "transcript_unavailable",
    )
    assert "compaction_count" not in missing


def _codex_rollout_rows(
    compactions: int,
    *,
    tokens: int | None,
    at: str,
    thread_id: str = THREAD,
    extra_meta_ids: tuple[str, ...] = (),
    include_nested_compacted_text: bool = False,
) -> list[dict]:
    rows: list[dict] = [{"type": "session_meta", "payload": {"id": thread_id}}]
    for idx in range(compactions):
        rows.append({
            "type": "event_msg", "timestamp": at,
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": 449_000}, "model_context_window": 475_000,
                "total_token_usage": {"input_tokens": 10_000_000 * (idx + 1)},
            }},
        })
        rows.append({"type": "compacted", "payload": {"message": ""}})
        if idx == 0 and extra_meta_ids:
            for meta_id in extra_meta_ids:
                rows.append({"type": "session_meta", "payload": {"id": meta_id}})
    if include_nested_compacted_text:
        rows.append({
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": '{"type":"compacted"}'},
        })
    if tokens is not None:
        rows.append({
            "type": "event_msg", "timestamp": at,
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": tokens}, "model_context_window": 475_000,
                "total_token_usage": {"input_tokens": 310_000_000},
            }},
        })
    return rows


def test_codex_lead_hands_over_once_after_fourth_compaction_with_grace_receipt_and_refusal(
    turn, tmp_path: Path
):
    """Defect class: Sol lead hands over before 4 compactions, ignores the 4th compaction, counts nested text or sibling rollouts, or loses grace/receipt/refusal behavior (#4272)."""
    from lu_machinery.fleet_comms.authority import AuthorityService, pending_delivery_snapshot

    plane_root = tmp_path / "plane-codex-compact4"
    plane_root.mkdir()
    now = datetime.now(UTC).timestamp()
    at = datetime.fromtimestamp(now, UTC).isoformat()
    turn("codex", "gpt-6.2-sol", 150_000)
    sessions_dir = tmp_path / "home/.codex/sessions/2026/12/18"
    rollout = sessions_dir / f"rollout-2026-12-18T00-00-00-{THREAD}.jsonl"
    # A sibling/subagent rollout with 5 compactions in the same sessions dir must never affect this turn.
    sibling_id = "019b2f00-1111-7222-8333-999999999999"
    sibling = sessions_dir / f"rollout-2026-12-18T00-05-00-{sibling_id}.jsonl"
    sibling.write_text(
        "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(5, tokens=100_000, at=at, thread_id=sibling_id)),
        encoding="utf-8",
    )

    # 3 compactions (right after 3rd compaction and at 455K tokens) + nested '"type":"compacted"' text: no handoff.
    for post_tokens in (None, 455_000):
        rollout.write_text(
            "".join(
                json.dumps(row) + "\n"
                for row in _codex_rollout_rows(3, tokens=post_tokens, at=at, include_nested_compacted_text=True)
            ),
            encoding="utf-8",
        )
        decision = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
        assert (decision["action"], decision["compaction_count"], decision["compactions"]) == (
            "continue", 3, "below_boundary",
        )
        assert _requests() == []
        assert coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now, plane_root=plane_root) is None

    # 4th compaction below 425K (right after compaction and at 424,999): keeps working, no handoff request yet.
    for below_tokens in (None, 424_999):
        rollout.write_text(
            "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(4, tokens=below_tokens, at=at)),
            encoding="utf-8",
        )
        below = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
        assert (below["action"], below["compaction_count"], below["compactions"], below["boundary_tokens"]) == (
            "continue", 4, "at_boundary", 425_000,
        )
        assert _requests() == []
        assert coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now, plane_root=plane_root) is None

    # 4th compaction at 425K triggers exactly one handoff request with 445K hard limit in this last stretch.
    rollout.write_text(
        "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(4, tokens=425_000, at=at)),
        encoding="utf-8",
    )
    first = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert (first["action"], first["duplicate"], first["compaction_count"], first["compactions"]) == (
        "handoff", False, 4, "at_boundary",
    )
    assert first["request"]["trigger"] == "compactions"
    assert (first["request"]["boundary_compactions"], first["request"]["compaction_count"]) == (4, 4)
    assert (first["request"]["boundary_tokens"], first["request"]["hard_tokens"]) == (425_000, 445_000)
    assert first["notification"]["delivered"] is True
    snap = pending_delivery_snapshot(TURN, root=plane_root, limit=10)
    assert snap["count"] == 1
    with AuthorityService(root=plane_root) as service:
        body = json.loads(service.read_message_body(snap["ids"][0]))
    assert (body["trigger"], body["boundary_compactions"], body["compaction_count"]) == ("compactions", 4, 4)

    # Repeat check returns the exact same request with no second notice.
    rollout.write_text(
        "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(4, tokens=435_000, at=at)),
        encoding="utf-8",
    )
    again = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 30.0, plane_root=plane_root)
    assert (again["action"], again["duplicate"], again["request"]) == ("handoff", True, first["request"])
    assert "notification" not in again
    assert len(_requests()) == 1

    # Child dispatches are refused with coordinator_handoff_required.
    refusal = coordinator_handoff.child_dispatch_refusal(TURN, NONCE, now=now + 40.0, plane_root=plane_root)
    assert refusal is not None and "coordinator_handoff_required" in refusal and "4-compaction" in refusal

    # Grace timeout at +601s terminates cleanly; hard ceiling at 445K inside grace stops before a 5th compaction.
    grace = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 601.0, plane_root=plane_root)
    assert grace["action"] == "terminate" and grace["terminate_reason"] == "coordinator_handoff_grace_timeout"
    assert "4 compactions" in grace["diagnostic"]

    rollout.write_text(
        "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(4, tokens=445_000, at=at)),
        encoding="utf-8",
    )
    ceiling = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 120.0, plane_root=plane_root)
    assert ceiling["action"] == "terminate" and ceiling["terminate_reason"] == "coordinator_handoff_hard_ceiling"
    assert "445000" in ceiling["diagnostic"]

    # If a 5th compaction happens anyway (with no prior request), the request comes at once even before the next token_count.
    coordinator_handoff.request_path(TURN, NONCE).unlink()
    rollout.write_text(
        "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(5, tokens=None, at=at)),
        encoding="utf-8",
    )
    fifth = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (fifth["action"], fifth["compaction_count"], fifth["request"]["trigger"]) == ("handoff", 5, "compactions")
    assert (fifth["request"]["boundary_tokens"], fifth["request"]["hard_tokens"]) == (425_000, 445_000)

    # Recording handoff_receipt exempts the closing turn from termination.
    store.replace({**store.read(TURN), store.HANDOFF_RECEIPT_KEY: {"outcome": "handoff"}})
    receipted = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 900.0, plane_root=plane_root)
    assert (receipted["action"], receipted["reason"]) == ("none", "handoff_receipt_recorded")


def test_codex_resumed_session_counts_only_this_turns_session_across_dates_and_repeated_meta(
    turn, tmp_path: Path
):
    """Defect class: a resumed Codex turn misses an earlier-day rollout, fails on repeated session_meta/thread.started, or mixes another session's compactions (#4272)."""
    now = datetime.now(UTC).timestamp()
    at = datetime.fromtimestamp(now, UTC).isoformat()
    record = turn("codex", "gpt-6.2-sol", 150_000)
    # Remove the default same-day rollout and place the resumed rollout under an earlier date directory.
    (tmp_path / "home/.codex/sessions/2026/12/18" / f"rollout-2026-12-18T00-00-00-{THREAD}.jsonl").unlink()
    older_dir = tmp_path / "home/.codex/sessions/2026/12/10"
    older_dir.mkdir(parents=True, exist_ok=True)
    resumed_rollout = older_dir / f"rollout-2026-12-10T00-00-00-{THREAD}.jsonl"
    # Newer rollout for a different session has 6 compactions and must never be counted.
    other_id = "019b2f00-1111-7222-8333-888888888888"
    newer_rollout = tmp_path / "home/.codex/sessions/2026/12/18" / f"rollout-2026-12-18T12-00-00-{other_id}.jsonl"
    newer_rollout.write_text(
        "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(6, tokens=100_000, at=at, thread_id=other_id)),
        encoding="utf-8",
    )
    # stdout.log carries repeated thread.started for the same resumed thread.
    Path(record["log_paths"]["stdout"]).write_text(
        json.dumps({"type": "thread.started", "thread_id": THREAD}) + "\n"
        + json.dumps({"type": "thread.started", "thread_id": THREAD}) + "\n",
        encoding="utf-8",
    )

    # 3 compactions across original + resumed session_meta (same thread id): stays below boundary.
    resumed_rollout.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in _codex_rollout_rows(3, tokens=200_000, at=at, extra_meta_ids=(THREAD,))
        ),
        encoding="utf-8",
    )
    below = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (below["action"], below["compaction_count"], below["compactions"]) == ("continue", 3, "below_boundary")

    # 4th compaction in the resumed session below 425K keeps working; at 425K triggers handoff once.
    resumed_rollout.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in _codex_rollout_rows(4, tokens=200_000, at=at, extra_meta_ids=(THREAD,))
        ),
        encoding="utf-8",
    )
    below4 = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (below4["action"], below4["compaction_count"], below4["compactions"]) == ("continue", 4, "at_boundary")

    resumed_rollout.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in _codex_rollout_rows(4, tokens=425_000, at=at, extra_meta_ids=(THREAD,))
        ),
        encoding="utf-8",
    )
    crossed = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (crossed["action"], crossed["compaction_count"], crossed["request"]["trigger"]) == ("handoff", 4, "compactions")


def test_codex_unreadable_compaction_count_reports_unknown_and_never_counts_as_zero(
    turn, tmp_path: Path, monkeypatch
):
    """Defect class: missing, empty, corrupt, symlinked, or foreign/mixed Codex rollout silently counts compactions as zero (#4272)."""
    plane_root = tmp_path / "plane-codex-unknown-compactions"
    plane_root.mkdir()
    monkeypatch.setattr(coordinator_handoff, "_unknown_since", {})
    now = datetime.now(UTC).timestamp()
    at = datetime.fromtimestamp(now, UTC).isoformat()
    record = turn("codex", "gpt-6.2-sol", 200_000)
    stdout = Path(record["log_paths"]["stdout"])
    sessions_dir = tmp_path / "home/.codex/sessions/2026/12/18"
    rollout = sessions_dir / f"rollout-2026-12-18T00-00-00-{THREAD}.jsonl"

    # Corrupt line before a valid 200K token_count: context is known, compaction count MUST be unknown (not 0).
    valid_200k = "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(0, tokens=200_000, at=at))
    rollout.write_text("{corrupt\n" + valid_200k, encoding="utf-8")
    corrupt = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now, plane_root=plane_root)
    assert (corrupt["action"], corrupt["context"], corrupt["context_tokens"]) == ("continue", "below_boundary", 200_000)
    assert (corrupt["compactions"], corrupt["compaction_reason"]) == ("unknown", "unreadable_record")
    assert "compaction_count" not in corrupt
    assert _requests() == []
    later = coordinator_handoff.enforce_running_turn(TURN, NONCE, now=now + 315.0, plane_root=plane_root)
    assert later["alert"]["reason"] == "unreadable_record"

    # Even with an unreadable compaction count, crossing the 460K token safety net STILL hands off without fabricating 0.
    valid_460k = "".join(json.dumps(row) + "\n" for row in _codex_rollout_rows(0, tokens=460_000, at=at))
    rollout.write_text("{corrupt\n" + valid_460k, encoding="utf-8")
    safety_net = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (safety_net["action"], safety_net["compactions"], safety_net["compaction_reason"]) == (
        "handoff", "unknown", "unreadable_record",
    )
    assert "compaction_count" not in safety_net and "compaction_count" not in safety_net["request"]
    assert safety_net["request"]["trigger"] == "tokens"
    coordinator_handoff.request_path(TURN, NONCE).unlink()

    # Empty rollout -> no_sample (never 0).
    rollout.write_text("", encoding="utf-8")
    empty = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (empty["action"], empty["compactions"], empty["compaction_reason"]) == ("continue", "unknown", "no_sample")
    assert "compaction_count" not in empty

    # Foreign or mixed session_meta (e.g. forked rollout containing another thread's meta) -> ambiguous_session.
    other_id = "019b2f00-1111-7222-8333-777777777777"
    for bad_rows in (
        [{"type": "compacted"}],  # missing session_meta
        _codex_rollout_rows(1, tokens=200_000, at=at, thread_id=other_id),  # foreign session_meta
        _codex_rollout_rows(1, tokens=200_000, at=at, extra_meta_ids=(other_id,)),  # mixed session_meta
    ):
        rollout.write_text("".join(json.dumps(row) + "\n" for row in bad_rows), encoding="utf-8")
        ambig = coordinator_handoff.check(TURN, NONCE, now=now)
        assert (ambig["action"], ambig["compactions"], ambig["compaction_reason"]) == (
            "continue", "unknown", "ambiguous_session",
        )
        assert "compaction_count" not in ambig

    # Symlinked rollout -> transcript_unavailable (never followed).
    outside = tmp_path / "outside-rollout.jsonl"
    outside.write_text(valid_200k, encoding="utf-8")
    rollout.unlink()
    rollout.symlink_to(outside)
    symlinked = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (symlinked["action"], symlinked["compactions"], symlinked["compaction_reason"]) == (
        "continue", "unknown", "transcript_unavailable",
    )
    assert "compaction_count" not in symlinked

    # Missing rollout -> transcript_unavailable.
    rollout.unlink()
    missing = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (missing["action"], missing["compactions"], missing["compaction_reason"]) == (
        "continue", "unknown", "transcript_unavailable",
    )
    assert "compaction_count" not in missing

    # Multi-thread stdout -> ambiguous_session.
    rollout.write_text(valid_200k, encoding="utf-8")
    stdout.write_text(
        json.dumps({"type": "thread.started", "thread_id": THREAD}) + "\n"
        + json.dumps({"type": "thread.started", "thread_id": other_id}) + "\n",
        encoding="utf-8",
    )
    multi_thread = coordinator_handoff.check(TURN, NONCE, now=now)
    assert (multi_thread["action"], multi_thread["compactions"], multi_thread["compaction_reason"]) == (
        "continue", "unknown", "ambiguous_session",
    )
    assert "compaction_count" not in multi_thread


def test_agy_keeps_token_only_handoff_rule_and_unregistered_harness_reports_unsupported(turn):
    """Defect class: compaction-count rules leak onto AGY, or an unregistered harness (e.g. Grok) fails to report unsupported_harness (#3977, #4272)."""
    turn("agy", "gemini-4-neon-high", 399_999)
    agy_below = coordinator_handoff.check(TURN, NONCE)
    assert (agy_below["action"], agy_below["context"], agy_below["boundary_tokens"]) == (
        "continue", "below_boundary", 400_000,
    )
    assert "boundary_compactions" not in agy_below and "compaction_count" not in agy_below

    assert coordinator_handoff.turn_compactions({"agent": "grok"}) == coordinator_handoff.CompactionCount(
        None, "unsupported_harness",
    )

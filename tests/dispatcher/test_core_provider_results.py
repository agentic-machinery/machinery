"""Provider run outcomes: attestation, failure classes, capacity, stdin and pipe handling."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import watchdog, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.telemetry import query
from tests.dispatcher.conftest import await_file, run_git
from tests.dispatcher.test_claude_usage_record import settle_claude as settle_claude
from tests.helpers.product_tree import configured_roots  # noqa: F401


def test_zombie_supervisor_fix_preserves_pid_reuse_cancellation_guard(monkeypatch):
    identity = worker._identity(os.getpid())
    record = dict(schema_version=2, status="running", pid=os.getpid(), process_start=identity)
    identities = iter([identity, f"{identity}-reused"])
    monkeypatch.setattr(worker.store, "read", lambda *_args: record)
    monkeypatch.setattr(worker, "_identity", lambda _pid: next(identities))
    send_signal = Mock()
    monkeypatch.setattr(worker.signal, "pidfd_send_signal", send_signal)
    with pytest.raises(ValueError, match="supervisor identity changed; cancellation refused"):
        worker.cancel("reused-supervisor")
    send_signal.assert_not_called()


def test_dispatch_returns_before_blocked_child_and_client_timeout_does_not_cancel(sandbox):
    task = sandbox.dispatch("blocked")
    pid = int(await_file(sandbox.tasks / f"{task[0]}.started"))
    assert worker._identity(pid)
    response = sandbox.cli("wait", task[0], "--run-nonce", task[1], "--timeout", "0.05", expected=124)
    assert json.loads(response.stdout)["status"] == "running"
    assert worker._identity(pid)
    (sandbox.tasks / f"{task[0]}.release").touch()
    record = sandbox.settle(task)
    assert record["status"] == "done"
    assert record["provider_terminal_failure"] is False
    assert Path(record["result_file"]).read_text() == "literal final response"
    assert record["returncode"] == 0
    assert "review_branch" not in record
    assert "pinned_head" not in record
    assert record["started_at"] <= record["finished_at"]
    assert record["duration_s"] > 0
    assert record["usage"] == {"tokens": 7}
    assert record["result_sha256"] == hashlib.sha256(b"literal final response").hexdigest()
    assert (sandbox.tasks / "logs" / f"{task[0]}.stderr.log").read_text() == "stub stderr\n"
    assert not {"resolved_model", "resolved_model_known", "resolved_model_source"} & record.keys()
    assert (sandbox.tasks / f"{task[0]}.json").stat().st_mode & 0o777 == 0o600
    assert Path(record["prompt_file"]).stat().st_mode & 0o777 == 0o600


# The unified Grok Build 2.x banner a Cursor launch identifies (``cursor-agent --version``) before the provider starts.
_UNIFIED_VERSION = 'if sys.argv[1:] == ["--version"]:\n    sys.exit(print("grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]"))\n'


@pytest.mark.parametrize("models", [
    [],
    # Mismatched fixtures (#1777): another variant, or two models in one stream, never attest the formal pin.
    ["Grok 4.7 256K Medium"], ["Grok 4.7 256K High", "Grok 4.7 500K High"],
])
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.usefixtures("grok_open")
def test_cursor_v2_record_never_attests_a_model_the_runtime_did_not_report(sandbox, monkeypatch, mode, models):
    from lu_machinery.review import record_cf_verdict as recorder

    binary_dir = sandbox.repo.parent / "bin"
    binary_dir.mkdir()
    host_bin = binary_dir / "agent-host-2.0.31-linux-x86_64"
    executable = binary_dir / "cursor-agent"
    events = [{"type": "system", "subtype": "init", "model": model} for model in models]
    events.append({"type": "result", "subtype": "success", "result": 'VERDICT: APPROVE\nchanges: "none"'})
    stdout = "\n".join(json.dumps(event) for event in events)
    host_bin.write_text(f"#!{sys.executable}\nimport sys\n{_UNIFIED_VERSION}sys.stdin.read()\nprint({stdout!r})\n")
    host_bin.chmod(0o755)
    executable.symlink_to(host_bin)
    sandbox.env["PATH"] = str(binary_dir) + os.pathsep + os.defpath
    sandbox.env["CURSOR_API_KEY"] = "stub-process-key"
    # Exercise runtime attribution without requesting a review from a route without a review profile.
    if mode == "workspace-write":
        run_git(sandbox.repo, "branch", "review-source", "HEAD")
        run_git(sandbox.repo, "push", "origin", "review-source")
    dispatched = sandbox.cli(
        "dispatch",
        "--agent",
        "cursor",
        "--model",
        "grok-4.7-high",
        "--prompt",
        "The prompt claims Grok 4.7 256K High",
        "--mode",
        mode,
        # A Grok model writes in the product only inside named paths (#3980).
        *(("--branch", "review-source", "--owned-path", "scripts/audit") if mode == "workspace-write" else ()),
    )
    record = sandbox.settle(dispatched.stdout.splitlines(), expected=0 if mode == "read-only" else 1)
    known = len(models) == 1
    assert record["schema_version"] == 2
    assert record["model"] == "grok-4.7-high"
    assert record["resolved_model"] == (models[0] if known else "unknown")
    assert record["resolved_model_known"] is known
    assert record["resolved_model_source"] == ("cursor-stream-json" if known else "pending")
    if mode == "read-only":

        def stop_before_forge(*_args):
            raise recorder.RecordError("synthetic stop before forge")

        monkeypatch.setattr(recorder, "_pr", stop_before_forge)
        reason = "^reviewer model unknown$" if known else "^Cursor reviewer model unknown$"
        with pytest.raises(recorder.RecordError, match=reason):
            recorder.reviewer_identity(record)
        assert not recorder.is_pr_review_dispatch(record)
        with pytest.raises(recorder.RecordError, match="review was not branch-pinned"):
            recorder.record(record["task_id"], task_root=sandbox.tasks, lock_root=sandbox.tasks / "locks")



@pytest.mark.usefixtures("grok_open")
def test_review_dispatch_resolves_a_running_cursor_author_only_from_its_stream_attestation(sandbox, capsys):
    """Defect (#12014): a running Cursor author's PR was unreviewable until its task exited."""
    binary_dir = sandbox.repo.parent / "bin"
    binary_dir.mkdir()
    emit_init = sandbox.tasks / "cursor.emit-init"
    release = sandbox.tasks / "cursor.release"
    first = json.dumps({"type": "system", "subtype": "init", "model": "Grok 4.7 256K High"})
    result = {"type": "result", "subtype": "success", "result": 'done\nchanges: "none"'}
    host_bin = binary_dir / "agent-host-2.0.31-linux-x86_64"
    executable = binary_dir / "cursor-agent"
    host_bin.write_text(
        f"#!{sys.executable}\nimport pathlib, sys, time\n{_UNIFIED_VERSION}sys.stdin.read()\n"
        "print('startup diagnostic', file=sys.stderr, flush=True)\n"
        f"print('startup noise\\n{{}}')\nprint({first[:-1]!r}, end='', flush=True)\n"
        f"while not pathlib.Path({str(emit_init)!r}).exists():\n    time.sleep(0.02)\n"
        "print('}', flush=True)\n"
        f"while not pathlib.Path({str(release)!r}).exists():\n    time.sleep(0.02)\nprint({json.dumps(result)!r})\n"
    )
    host_bin.chmod(0o755)
    executable.symlink_to(host_bin)
    sandbox.env["PATH"] = str(binary_dir) + os.pathsep + os.defpath
    sandbox.env["CURSOR_API_KEY"] = "stub-process-key"
    author = sandbox.cli("dispatch", "--agent", "cursor", "--model", "grok-4.7-high", "--prompt", "Author a change",
                         "--mode", "workspace-write", "--owned-path", "scripts/audit").stdout.splitlines()
    record_path = sandbox.tasks / f"{author[0]}.json"
    before_init = json.loads(await_file(record_path, ready=lambda content: bool(json.loads(content)["last_output_at"])))
    assert before_init["first_output_at"] is None
    emit_init.touch()
    await_file(record_path, ready=lambda content: json.loads(content)["resolved_model_known"])
    running = json.loads(sandbox.cli("status", author[0]).stdout)
    assert running["status"] == "running"
    assert (running["resolved_model"], running["resolved_model_known"], running["resolved_model_source"]) == (
        "Grok 4.7 256K High", True, "cursor-stream-json")
    fields = ("requested_at", "worktree_reserved_at", "provider_started_at", "first_output_at")
    times = [datetime.fromisoformat(running[field]) for field in fields]
    assert times == sorted(times)
    sandbox.review_models("echo")
    head = run_git(sandbox.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m",
                   f"authored change\n\nX-Agent: cursor/{author[0]}")
    run_git(sandbox.repo, "branch", "review-source", head)
    run_git(sandbox.repo, "push", "origin", "review-source")
    review = sandbox.cli(
        "dispatch", "--agent", "sol", "--model", "echo", "--prompt",
        '{"schema_version":"code-review-findings.v1","overall":{"correctness":"correct","explanation":"No defects.",'
        '"confidence":0.9,"review_complete":true},"findings":[]}',
        "--require-review-verdict", "--mode", "read-only", "--branch", "review-source",
        expected=0,
    )
    assert sandbox.settle(review.stdout.splitlines())["status"] == "done"
    release.touch()
    settled = sandbox.settle(author, expected=1)
    assert settled["resolved_model_known"] is True
    assert settled["first_output_at"] == running["first_output_at"] < settled["last_output_at"]
    assert query.main(["--scope", "all", "--batch-state", str(sandbox.tasks.parent), "trace", author[0]]) == 0
    trace = json.loads(capsys.readouterr().out)
    settlement = next(entry for entry in trace["result"]["timeline"]
                      if entry.get("task_id") == author[0] and entry["event_type"] == "task.settled")
    assert {field: settlement[field] for field in fields} == {field: running[field] for field in fields}
    split = settlement["dispatch_to_first_output_s"]
    assert split == dict(zip(
        ("request_to_reserve", "reserve_to_start", "start_to_first_output"),
        (round((end - start).total_seconds(), 3) for start, end in pairwise(times)),
        strict=True,
    ))
    print(json.dumps({**{field: settlement[field] for field in fields}, "dispatch_to_first_output_s": split}))



@pytest.mark.parametrize(
    ("terminal", "attested_model"),
    [("SUCCESS", "gemini-4-hydrogen-medium"), ("ERROR", "gemini-4-hydrogen-medium"), ("ERROR", None)],
)
def test_agy_stream_from_another_model_family_settles_as_a_failure(sandbox, terminal, attested_model):
    """Defect: a silently substituted model was credited as the requested one."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    windows = {
        "five_hour": {"used_pct": 1.0, "remaining_pct": 99.0},
        "weekly": {"used_pct": 10.0, "remaining_pct": 90.0},
    }
    body = json.dumps({
        "agents": {"gemini": {
            "status": "hot",
            "codexbar": {
                "stale": False, "freshness": "fresh", "weekly_used_pct": 22.0,
                "claude_gpt_windows": windows,
            },
            "claude_gpt_windows": windows,
        }},
    }).encode()

    class _Budget(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?", 1)[0] != "/api/state/routing-budget":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Budget)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sandbox.env["DELEGATE_MONITOR_API"] = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        binary_dir = sandbox.repo.parent / "bin"
        binary_dir.mkdir()
        events = ([{"event": "init", "init": {"model": attested_model}}] if attested_model else [])
        events.append({"event": "result", "result": {"status": terminal, "response": "done"}})
        stdout = "\n".join(json.dumps(event) for event in events) + "\n"
        executable = binary_dir / "agy"
        executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({stdout!r}, end='')\n")
        executable.chmod(0o755)
        sandbox.env["PATH"] = str(binary_dir) + os.pathsep + os.defpath
        dispatched = sandbox.cli(
            "dispatch", "--agent", "agy", "--model", "claude-opus-5-5", "--prompt", "Reply with one word.",
            "--mode", "workspace-write",
        )
        record = sandbox.settle(dispatched.stdout.splitlines(), expected=1)
        assert record["status"] == "failed"
        assert record["model"] == "claude-opus-5-5-high"
        assert record["resolved_model"] == (attested_model or "unknown")
        assert record["resolved_model_known"] is (attested_model is not None)
        assert record["resolved_model_source"] == ("agy-stream-json" if attested_model else "pending")
        refusal = (
            "agy_model_identity_unverified: "
            "requested claude-opus-5-5-high (anthropic), attested "
            + ("gemini-4-hydrogen-medium (google)" if attested_model else "none (unknown)")
        )
        if terminal == "ERROR":
            provider_error = "agy: terminal result unsuccessful (ERROR)"
            assert record["error"] == record["provider_terminal_error"] == provider_error
            assert record["provider_failure_rescue_refusal"] == refusal
        else:
            assert record["error"] == refusal
        assert record["provider_terminal_failure"] is False
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def supervise_agy(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "logs").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-b", "main")
    run_git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "Fixture base")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.agy_sandbox, "verify", lambda *_args: ({}, None, None))
    monkeypatch.setattr(worker.agy_sandbox, "unavailable", lambda: None)
    monkeypatch.setattr(worker.agy_sandbox, "scratch", lambda _task_id: tmp_path / "provider-scratch")
    head = run_git(repo, "rev-parse", "HEAD")

    def run(code, model="gemini-4-neon-high"):
        monkeypatch.setattr(worker.runtime_context, "build", lambda _spec, env: Invocation(
            [sys.executable, "-c", code], None, env, None,
        ))
        spec = TaskSpec(
            "agy-terminal-error", "agy", model, None, "read-only", repo,
            tmp_path / "source.prompt", tasks / "agy-terminal-error.result",
        )
        prompt = b"Review the fixture."
        spec.prompt_file.write_bytes(prompt)
        record = worker.store.new_record(spec, {"key": "public", "github": "example/fixture"}, "main", head,
                                         {"research_owned_path": []})
        record["prompt_file"] = str(tasks / "agy-terminal-error.prompt")
        path = worker.store.create(record, prompt)
        worker.supervise(path)
        return json.loads(path.read_text()), spec.final_file

    return run


@pytest.mark.parametrize("placed", [True, False])
@pytest.mark.parametrize(("terminal", "stderr"), [
    ({}, "print timeout after 2h1m0s while the agent was waiting on background task(s)\nterminating 1 background task(s)"),
    ({"finished_reason": "print_timeout"}, ""),
    ({"reason": "print_timeout"}, ""),
    ({}, "print timeout after 120m with turn in progress"),
])
def test_agy_print_timeout_never_delivers_an_interim_success(supervise_agy, tmp_path, placed, terminal, stderr):
    """AGY can exit zero with a partial response when its own print deadline expires."""
    stdout = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Waiting.", **terminal}})
    if placed:
        run = Mock()
        run.imported_output.side_effect = lambda _, name: {"stdout": stdout.encode(), "stderr": stderr.encode()}.get(name)
        result = tmp_path / "final"
        spec = TaskSpec("placed-timeout", "agy", "gemini-4-neon-high", None, "workspace-write", tmp_path,
                        tmp_path / "prompt", result)
        record = {"agent": "agy", "placement": {}}
        worker._settle_placed_provider(run, spec, record, Mock(n=1, returncode=0), tmp_path / "out", tmp_path / "err", None)
        run.abandon.assert_called_once_with("timeout", "print_timeout")
        status, error = run.abandon.call_args.args
        worker._project_placement(record, {"status": status, "error": error})
    else:
        record, result = supervise_agy(f"import sys\nprint({stdout!r})\nsys.stderr.write({stderr!r})")
    assert (record["status"], record["error"], record["kill_reason"]) == ("timeout", "print_timeout", "print_timeout")
    assert not result.exists()


@pytest.mark.parametrize(("status_code", "expected_status", "terminal_error", "stderr", "diagnostic"), [
    (
        3, "rate_limited", "API error: capacity limit",
        (
            'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,"code_kind":"http","retryable":true,'
            '"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 1h43m57s."}\n'
        ),
        "Individual quota reached. Resets in 1h43m57s.",
    ),
    (1, "failed", None, "Error: invalid --json-schema: invalid regular expression\n\nUsage of agy:\n",
     "invalid regular expression"),
], ids=["quota", "schema"])
def test_agy_stderr_diagnostic_is_findable_from_the_task_record(
    supervise_agy, status_code, expected_status, terminal_error, stderr, diagnostic,
):
    """Defect class: an AGY quota or schema refusal points to an unlisted diagnostic stream."""
    stdout = "" if terminal_error is None else json.dumps({
        "event": "result", "result": {"status": "ERROR", "error": terminal_error},
    }) + "\n"
    record, result = supervise_agy(
        f"import sys\nprint({stdout!r}, end='')\nsys.stderr.write({stderr!r})\nsys.exit({status_code})"
    )

    assert (record["status"], record["returncode"]) == (expected_status, status_code)
    assert "the task's retained stream" in record["error"]
    assert not result.exists()
    # The supervisor already captures the bytes in the task log directory.
    assert (result.parent / "logs" / f"{result.stem}.stderr.log").read_text() == stderr
    assert (result.parent / record["retained_stream"]["stderr"]).read_text() == stderr
    assert diagnostic not in json.dumps(record)


@pytest.mark.parametrize("failure", [
    None, "unclassified", "missing", "truncated", "schema", "over_deep", "dirty_stream", "wrong_model",
    "linger", "model_selection", "incomplete", "unknown_status",
])
def test_agy_terminal_error_settles_only_a_valid_read_only_review(supervise_agy, monkeypatch, failure):
    """Defect: AGY exit 0 with terminal ERROR discarded a complete Carbon review."""
    valid = json.dumps({
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "correct", "confidence": 0.9, "explanation": "No defects.", "review_complete": True},
        "findings": [],
    })
    response = {
        "missing": None, "truncated": valid[:-1], "schema": '{"findings": []}', "over_deep": "[" * 513 + "]" * 513,
    }.get(failure, valid)
    terminal = {
        "status": "UNKNOWN" if failure == "unknown_status" else "ERROR",
        "error": {"unclassified": "fixture", "model_selection": "invalid model selection: fixture"}.get(
            failure, "API error: fixture",
        ),
    }
    if response is not None:
        terminal["response"] = response + '\nchanges: "none"'
    model = "gemini-4-neon-high"
    attested = "claude-opus-5-5-high" if failure == "wrong_model" else model
    events = [
        {"event": "init", "init": {"model": attested}},
        {"event": "result", "result": terminal},
    ]
    if failure == "incomplete":
        events.insert(1, {"event": "step_update", "step_update": {
            "step_index": 4, "state": "ACTIVE", "tool_name": "run_command",
        }})
    stream = "\n".join(json.dumps(event) for event in events) + "\n"
    if failure == "dirty_stream":
        stream += "{"
    code = f"print({stream!r}, end='', flush=True)"
    if failure == "linger":
        monkeypatch.setattr(watchdog, "TERMINAL_EXIT_GRACE_S", 0.1)
        monkeypatch.setattr(worker, "TERMINAL_EXIT_GRACE_S", 0.1)
        code += "\nimport signal\nsignal.pause()"
    settled, result = supervise_agy(code, model)
    error_class = {"unclassified": "unclassified", "model_selection": "model_selection"}.get(failure, "transport")
    terminal_status = "unrecognized" if failure == "unknown_status" else "ERROR"
    terminal_error = (
        f"agy: terminal result unsuccessful ({terminal_status}): {error_class} error; "
        "its text is in the task's retained stream"
    )
    if failure == "linger":
        assert settled["returncode"] < 0
    else:
        assert settled["returncode"] == 0, settled["error"]
    if failure in (None, "unclassified"):
        assert settled["status"] == "done"
        assert settled["error"] is None
        assert settled["provider_terminal_failure"] is False
        assert settled["transport_warning"] == terminal_error
        assert result.read_text() == valid
    else:
        assert settled["status"] == "failed"
        assert "transport_warning" not in settled
        if failure != "wrong_model":
            assert settled["error"] == terminal_error
    assert (result.parent / settled["retained_stream"]["stdout"]).read_text() == stream


@pytest.mark.parametrize(
    ("model", "state", "code", "empty_text", "empty_error"),
    [("fail", "failed", 17, None, None), ("error", "failed", 0, None, None),
     ("empty", "no_deliverable", 0, None, None), ("empty", "no_deliverable", 0, "", None),
     ("empty", "no_deliverable", 0, " \n\t", None),
     ("empty", "no_deliverable", 0, None, "codex: missing completion or final text"),
     ("empty", "no_deliverable", 0, None, "claude: missing final text"),
     ("empty", "no_deliverable", 0, None, "cursor: missing result"),
     ("empty", "no_deliverable", 0, None, "agy: missing final text"),
     ("empty", "no_deliverable", 0, None, "muse missing final response"),
     ("empty", "no_deliverable", 0, None, "opencode missing final response"),
     ("empty", "failed", 17, None, None),
     ("empty", "failed", 0, None, "codex: terminal error"),
     ("empty", "failed", 0, None, "claude: terminal result unsuccessful"),
     ("empty", "failed", 0, None, "opencode terminal error"),
     ("empty", "failed", 0, None, "agy: incomplete run"),
     ("crash", "crashed", -9, None, None)],
)
def test_nonzero_error_empty_and_signal_cannot_report_done(sandbox, model, state, code, empty_text, empty_error):
    if model == "empty":
        stub = sandbox.repo / "lu_machinery/dispatcher/providers/codex.py"
        stub.write_text(stub.read_text().replace(
            'final_text if final_text is not None else stdout.strip(),', f'{empty_text!r},',
        ).replace(
            '"terminal error" if "PARSE_ERROR" in stdout else None,', f'{empty_error!r},',
        ).replace('return 17 if model == "fail" else 0', f'return {code}'))
    record = sandbox.settle(sandbox.dispatch(model), expected=1)
    assert record["status"] == state
    assert record["returncode"] == code
    assert record["provider_terminal_failure"] is (state == "failed")
    if model == "empty":
        if state == "no_deliverable":
            assert record["no_deliverable_reason"] == "missing_final_message"
        else:
            assert "no_deliverable_reason" not in record
            assert record["provider_terminal_status"] == "failed"
            assert record["provider_terminal_error"] == record["error"]
        result = Path(record["result_file"])
        assert (result.read_text() if result.exists() else None) == empty_text
        assert record["result_sha256"] == (
            hashlib.sha256(empty_text.encode()).hexdigest() if empty_text is not None else None
        )


def test_provider_capacity_ends_rate_limited(sandbox):
    """Defect (FR-39): a provider out of capacity is a retryable condition, not a failed task."""
    record = sandbox.settle(sandbox.dispatch("capacity"), expected=1)
    assert (record["status"], record["returncode"]) == ("rate_limited", 1)
    # Expire the first outcome so the write launch can reach provider settlement.
    record.update(started_at="2000-01-01T00:00:00Z", finished_at="2000-01-01T00:00:01Z")
    (sandbox.tasks / f"{record['task_id']}.json").write_text(json.dumps(record), encoding="utf-8")
    record = sandbox.settle(sandbox.dispatch("capacity-dirty", "--mode", "workspace-write"), expected=1)
    assert record["status"] == "rate_limited"


@pytest.mark.parametrize("placed", [False, True])
def test_worker_persists_typed_provider_refusal_at_settlement(settle_claude, tmp_path, placed):
    """Defect: local or placed settlement loses the parser's typed provider refusal."""
    usage = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"), 0)
    events = [
        {"type": "assistant", "parent_tool_use_id": None, "error": "billing_error",
         "message": {"model": "<synthetic>", "content": []}},
        {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 400, "usage": usage},
    ]
    if placed:
        run = Mock()
        run.imported_output.side_effect = lambda _, name: (
            "\n".join(map(json.dumps, events)).encode() if name == "stdout" else None
        )
        child = Mock(n=1, returncode=1)
        spec = TaskSpec("placed-refusal", "claude", "claude-opus-5-5", None, "read-only", tmp_path,
                        tmp_path / "prompt", tmp_path / "result")
        record = {}
        worker._settle_placed_provider(run, spec, record, child, tmp_path / "stdout", tmp_path / "stderr", None)
        assert run.abandon.call_args.args[0] == "failed"
    else:
        record = settle_claude(events)
        assert record["status"] == "failed", record["error"]
    assert record["resolved_model_known"] is False
    assert record["provider_terminal_error_code"] == "billing_error"
    assert {key: record["usage"][key] for key in usage} == usage


def test_provider_capacity_is_rate_limited_when_an_output_schema_is_bound(sandbox):
    schema = sandbox.repo / "schema.json"
    schema.write_text('{"type":"object","required":["verdict"]}')
    record = sandbox.settle(sandbox.dispatch("capacity", "--output-schema", str(schema)), expected=1)
    assert (record["status"], record["returncode"]) == ("rate_limited", 1)


def test_provider_final_file_and_exact_stdin_bytes(sandbox):
    result = sandbox.cli(
        "dispatch", "--agent", "codex", "--model", "file", "--prompt-file", "-", stdin="exact\nbytes\n"
    )
    record = sandbox.settle(result.stdout.splitlines())
    assert Path(record["result_file"]).read_bytes() == b"exact\nbytes\n"
    assert record["prompt_sha256"] == hashlib.sha256(b"exact\nbytes\n").hexdigest()
    assert record["result_sha256"] == hashlib.sha256(b"exact\nbytes\n").hexdigest()


@pytest.mark.parametrize("model", ["file", "echo"])
def test_prompt_over_pipe_buffer_reaches_late_reading_child_complete(sandbox, model):
    stub = sandbox.repo / "lu_machinery/dispatcher/providers/codex.py"
    stub.write_text(stub.read_text().replace(
        '    text = sys.stdin.buffer.read().decode()',
        '    time.sleep(0.5)\n    text = sys.stdin.buffer.read().decode()',
    ))
    prompt = ("0123456789abcdef" * 65536).encode()
    result = sandbox.cli(
        "dispatch", "--agent", "codex", "--model", model, "--prompt-file", "-",
        stdin=prompt.decode(),
    )
    record = sandbox.settle(result.stdout.splitlines())
    received = Path(record["result_file"]).read_bytes()
    assert record["status"] == "done"
    assert len(received) == len(prompt)
    assert received == prompt
    assert hashlib.sha256(received).hexdigest() == hashlib.sha256(prompt).hexdigest()
    assert record["result_sha256"] == hashlib.sha256(prompt).hexdigest()


@pytest.mark.parametrize("model,structured", [("echo", False), ("file", True), ("dirty", False)])
@pytest.mark.parametrize("requested", [False, True])
def test_fixture_never_adds_unrequested_reports_or_drops_a_requested_edit(tmp_path, model, structured, requested):
    """A missing report in success fixtures can mask unrelated delivery and receipt regressions."""
    prompt = tmp_path / "input.prompt"
    result = tmp_path / "reply"
    body = '{"message":"Dispatch change-report-v1. user data"}'
    header = "Dispatcher-provided shared skills\n"
    if requested:
        header += "Dispatch change-report-v1. Report persistent changes.\n"
    run = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("stub_provider.py")), model, str(prompt), str(result)],
        input=header + "<dispatch-context>\n{}\n</dispatch-context>\n\n" + body,
        cwd=tmp_path, env={"TMPDIR": str(tmp_path), "STUB_STRUCTURED": "1" if structured else ""},
        text=True, capture_output=True, check=True, timeout=15,
    )
    reply = result.read_text() if model == "file" else run.stdout.removesuffix("\n")
    if not requested:
        assert reply == body
    elif structured:
        assert json.loads(reply) == {"payload": json.loads(body), "changes": "none"}
    else:
        text, changes = reply.split("\nchanges: ")
        assert text == body
        assert json.loads(changes) == ({"files": ["delivered.txt"], "outside": []} if model == "dirty" else "none")


pytestmark = pytest.mark.usefixtures("configured_roots")

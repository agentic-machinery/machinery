"""Admission and spawn refusals: Claude account, plan headroom, advisor, pool, disk, credit lane and stale spawn recovery."""

import dataclasses
import json
import logging
import os
import signal
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import git, providers, store, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from tests.agent_runtime.attempt_boundary_support import _private_json
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

CURRENT_SOL = current_sol()


def _assert_pre_start_refusal(record, cause, *, status="failed"):
    assert record["status"] == status
    assert record["never_started_reason"] == cause
    assert record.get("provider_pgid") is None and record["usage"] is None
    assert "admission_hold" not in record


def _admission_refusal(task_id):
    [refusal] = [record for record in store.list_tasks() if record.get("requested_task_id") == task_id]
    return refusal


def _assert_capacity_diagnostic(record, reason, retryable):
    from lu_machinery.telemetry.emit import settlement_event

    event = settlement_event(record, repos={})
    assert (event["refusal_reason"], event["refusal_stage"], event["refusal_retryable"]) == (
        reason, "dispatch_capacity", retryable,
    )




@pytest.mark.parametrize(
    "extra,code",
    [
        # Ported from tests/test_delegate.py (the claude_account refusal table): unknown labels.
        (["--agent", "claude", "--claude-account", "c"], "claude_account_unknown"),
        (["--agent", "claude", "--claude-account", "B"], "claude_account_unknown"),
        (["--agent", "codex", "--claude-account", "b"], "claude_account_seat_unsupported"),
        (["--agent", "claude", "--claude-account", "b"], "claude_account_ambient_conflict"),
        # API-key labels (C-2643): the same guard, and only their exact names.
        (["--agent", "claude", "--claude-account", "kk"], "claude_account_ambient_conflict"),
        (["--agent", "claude", "--claude-account", "szb"], "claude_account_ambient_conflict"),
        (["--agent", "claude", "--claude-account", "KK"], "claude_account_unknown"),
        (["--agent", "codex", "--claude-account", "szb"], "claude_account_seat_unsupported"),
    ],
)
def test_dispatch_records_claude_account_refusal_before_worktree_or_slot(tmp_path, monkeypatch, capsys, extra, code):
    from lu_machinery.dispatcher import cli

    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-ambient-" + "e" * 30)
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(tmp_path / "absent.json"))
    for target, name in ((git, "create_worktree"), (git, "resolve_repo"), (worker, "start")):
        monkeypatch.setattr(target, name, lambda *_a, _name=name, **_k: pytest.fail(f"{_name} ran before refusal"))

    assert cli.main(["dispatch", "--task-id", "claude-account-refused", "--prompt", "test", "--model", "m", *extra]) == 2

    err = capsys.readouterr().err
    assert f"CLAUDE_ACCOUNT_REFUSED: {code}\n" in err
    assert "fixture-ambient" not in err
    refusal = _admission_refusal("claude-account-refused")
    _assert_pre_start_refusal(refusal, "account_check")
    assert {path.name for path in tasks.iterdir()} == {f"{refusal['task_id']}.json", f"{refusal['task_id']}.json.lock"}


@pytest.fixture
def api_key_budget_binding(tmp_path, monkeypatch):
    binding = tmp_path / "claude_accounts.json"
    entries = {label: {"config_dir": str(tmp_path / label)} for label in ("kk", "szb")}
    _private_json(binding, {"schema_version": 1, "accounts": entries})
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(binding))
    return binding


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_claude_argv_caps_an_api_key_run_and_leaves_a_subscription_run_alone(tmp_path, mode, api_key_budget_binding):
    """An uncapped paid run is the defect: only an API-key label carries ``--max-budget-usd``."""
    spec = TaskSpec("cap", "claude", "m", None, mode, tmp_path, tmp_path / "p", tmp_path / "f")
    spec.prompt_file.write_bytes(b"prompt")
    build = providers.load("claude").build
    for label in ("kk", "szb"):
        invocation = build(dataclasses.replace(spec, claude_account=label), {})
        assert invocation.argv[invocation.argv.index("--max-budget-usd") + 1] == "20.00"
        assert invocation.env.get("CLAUDE_CODE_PROMPT_CACHE_TTL") == ("1h" if mode == "workspace-write" else None)
    lowered = dataclasses.replace(spec, claude_account="kk", options={"max_budget_usd": "2.5"})
    assert build(lowered, {}).argv[build(lowered, {}).argv.index("--max-budget-usd") + 1] == "2.50"
    for label in ("a", "b", None):
        invocation = build(dataclasses.replace(spec, claude_account=label), {})
        assert "--max-budget-usd" not in invocation.argv
        assert "CLAUDE_CODE_PROMPT_CACHE_TTL" not in invocation.env


def test_api_key_budget_uses_only_its_label_limit_and_refuses_an_invalid_cap(tmp_path, api_key_budget_binding):
    """The hardcoded cap refused valid requests above the default, regardless of account policy."""
    from lu_machinery.dispatcher import admission

    binding = api_key_budget_binding
    contents = json.loads(binding.read_text())
    contents["accounts"]["kk"]["max_budget_usd"] = 37.25
    _private_json(binding, contents)
    assert admission.claude_budget("kk", "30") == 30
    assert admission.claude_budget("kk", None) == 37.25
    assert admission.claude_budget("szb", None) == 20
    with pytest.raises(ValueError, match="claude_account_budget_cap_invalid"):
        admission.claude_budget("kk", "37.26")
    spec = TaskSpec("cap", "claude", "m", None, "read-only", tmp_path, tmp_path / "p", tmp_path / "f",
                    claude_account="kk")
    spec.prompt_file.write_bytes(b"prompt")
    argv = providers.load("claude").build(spec, {}).argv
    assert argv[argv.index("--max-budget-usd") + 1] == "37.25"

    for invalid_cap in (None, True, 0, -1, "37.25", 0.001, float("nan"), float("inf")):
        contents["accounts"]["kk"]["max_budget_usd"] = invalid_cap
        _private_json(binding, contents)
        with pytest.raises(ValueError, match="claude_account_budget_cap_unresolved"):
            admission.claude_budget("kk", "1")


def _plan_headroom_policy(tmp_path, monkeypatch, used, **extra):
    from lu_machinery.dispatcher import headroom

    path = tmp_path / "model-pause.json"
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 90}], **extra}
    path.write_text(json.dumps(policy), encoding="utf-8")
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    monkeypatch.setattr(headroom.model_pause, "routing_budget_used_pct", lambda _lane, *, account: used)
    return headroom


def test_check_plan_judges_an_api_key_account_by_its_spend_cap(tmp_path, monkeypatch, api_key_budget_binding):
    """Defect (#12356): an API-key account has no plan meter, so the plan cap refused it as unknown usage."""
    headroom = _plan_headroom_policy(tmp_path, monkeypatch, None)
    record = {"claude_account": "kk", "mode": "read-only"}
    headroom.check_plan("claude", "claude-opus-5-6", record)
    with pytest.raises(ValueError, match=r"^CLAUDE_ACCOUNT_REFUSED: claude_account_budget_cap_invalid$"):
        headroom.check_plan("claude", "claude-opus-5-6", {**record, "max_budget_usd": "1000"})
    _plan_headroom_policy(tmp_path, monkeypatch, None, pauses=[{"pattern": "claude-*", "until": "2999-01-01T00:00:00Z"}])
    with pytest.raises(headroom.model_pause.ModelPausedRefused, match="MODEL_PAUSED"):
        headroom.check_plan("claude", "claude-opus-5-6", record)


@pytest.mark.parametrize(("used", "reason"), [(95.0, "MODEL_HEADROOM:"), (None, "MODEL_HEADROOM_USAGE_UNKNOWN:")])
def test_check_plan_keeps_subscription_plan_headroom(tmp_path, monkeypatch, used, reason):
    """Control (#12356): a subscription account is still judged by its plan meter."""
    headroom = _plan_headroom_policy(tmp_path, monkeypatch, used)
    for label in ("a", "b"):
        with pytest.raises(headroom.model_pause.ModelPausedRefused, match=f"^{reason}"):
            headroom.check_plan("claude", "claude-opus-5-6", {"claude_account": label, "mode": "read-only"})
    _plan_headroom_policy(tmp_path, monkeypatch, 50.0)
    headroom.check_plan("claude", "claude-opus-5-6", {"claude_account": "a", "mode": "read-only"})


@pytest.mark.parametrize(
    ("model", "mode", "options", "advised"),
    [
        ("claude-opus-5-6", "workspace-write", {}, False),
        ("claude-opus-5-6", "read-only", {}, False),
        ("claude-haiku-5-5", "workspace-write", {}, False),
        ("claude-haiku-5-5", "workspace-write", {"advisor": "opus"}, True),
        ("opus[1m]", "workspace-write", {}, False),
        ("haiku", "workspace-write", {}, False),
        ("haiku", "workspace-write", {"advisor": "opus"}, True),
    ],
)
def test_claude_advisor_is_attached_only_to_the_approved_runs(tmp_path, model, mode, options, advised, api_key_budget_binding):
    """Advisor spend outside the approved scope is the defect: only the approved runs carry ``--advisor opus``."""
    spec = TaskSpec("adv", "claude", model, None, mode, tmp_path, tmp_path / "p", tmp_path / "f", options=options)
    spec.prompt_file.write_bytes(b"prompt")
    for label in (None, "kk"):
        invocation = providers.load("claude").build(dataclasses.replace(spec, claude_account=label), {})
        assert ("--advisor" in invocation.argv) is advised
        if advised:
            assert invocation.argv[invocation.argv.index("--advisor") + 1] == "opus"
            assert invocation.argv[invocation.argv.index("--model") + 1].startswith("claude-haiku-5-5")
            assert "CLAUDE_CODE_DISABLE_ADVISOR_TOOL" not in invocation.env
            assert "DISABLE_TELEMETRY" not in invocation.env
        else:
            assert invocation.env["CLAUDE_CODE_DISABLE_ADVISOR_TOOL"] == "1"


_OPUS = "claude-opus-5-6"
_HAIKU = "claude-haiku-5-5"
_NEWEST_OPUS = "claude-opus-5-6"  # what the bare alias runs


@pytest.mark.parametrize(
    ("requested", "main_thread", "auxiliary", "usage", "attested", "expected_status"),
    [
        pytest.param("haiku[1m]", (_HAIKU,), (_OPUS,), (_HAIKU, _OPUS), _HAIKU, "done",
                     id="advised-attestation-lost-in-finally"),
        pytest.param("haiku", ("claude-sonnet-4-6",), (_OPUS,), ("claude-sonnet-4-6", _OPUS),
                     "claude-sonnet-4-6", "failed", id="advised-fallback-model"),
        pytest.param("haiku", (), (), (_HAIKU,), None, "failed", id="request-echo-attested"),
        pytest.param("haiku", (), (_OPUS,), (_OPUS,), None, "failed", id="advisor-attested"),
        pytest.param("opus", (_NEWEST_OPUS,), (_HAIKU,), (_NEWEST_OPUS, _HAIKU), _NEWEST_OPUS, "done", id="subagent-attested"),
        pytest.param("opus", (_NEWEST_OPUS, "claude-opus-5"), (), (_NEWEST_OPUS, "claude-opus-5"), None, "failed",
                     id="mid-run-refusal-fallback-accepted"),
        pytest.param("opus", (_NEWEST_OPUS, "claude-opus-4-8"), (_HAIKU,), (_NEWEST_OPUS, "claude-opus-4-8", _HAIKU),
                     None, "failed", id="answering-model-lost-after-cybersecurity-fallback"),
        pytest.param("opus", (_NEWEST_OPUS, "claude-opus-4-8"), (), (_NEWEST_OPUS, "claude-opus-4-8"), None,
                     "rate_limited", id="answering-model-lost-on-overload-after-fallback"),
        pytest.param("opus", (_NEWEST_OPUS,), (_HAIKU,), (_HAIKU,), None, "failed", id="subagent-usage-disagreement"),
        pytest.param("opus", (_NEWEST_OPUS,), (), (_NEWEST_OPUS,), _NEWEST_OPUS, "done", id="request-echo-instead-of-plain-executor"),
    ],
)
def test_claude_worker_settles_from_executed_model(
    tmp_path, monkeypatch, requested, main_thread, auxiliary, usage, attested, expected_status,
):
    from lu_machinery.dispatcher import environment
    from lu_machinery.dispatcher.providers import claude

    # Minimal identity fields from Claude Code's recorded stream, with fixture-only identifiers.
    init_model = _HAIKU if requested == "opus" else claude.model_id(requested)
    events = [{"type": "system", "subtype": "init", "model": init_model},
              {"type": "assistant", "parent_tool_use_id": None, "message": {"model": "<synthetic>"}}]
    events.extend({"type": "assistant", "parent_tool_use_id": None, "message": {"model": model}}
                  for model in main_thread)
    events.extend({"type": "assistant", "parent_tool_use_id": "fixture-tool", "message": {"model": model}}
                  for model in auxiliary)
    events.append({"type": "result", "subtype": "success", "is_error": False, "result": 'done\nchanges: "none"',
                   "modelUsage": {model: {"canonicalModel": model} for model in usage}})
    if expected_status == "rate_limited":
        events[-1] |= {"is_error": True, "api_error_status": 529, "result": "API Error: 529 Overloaded."}
    stream = "\n".join(map(json.dumps, events))
    code = f"import sys\nsys.stdin.read()\nprint({stream!r})\n"
    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    scratch_base = tmp_path / "scratch"
    scratch_base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", scratch_base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.setattr(claude, "build", lambda spec, env: Invocation([sys.executable, "-c", code], b"", env, None))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_args: {})
    monkeypatch.setattr(worker, "_enforce_delivery", lambda *_args: None)
    spec = TaskSpec("attested", "claude", requested, None, "workspace-write", tmp_path,
                    tmp_path / "input.prompt", tasks / "attested.result")
    spec.prompt_file.write_bytes(b"prompt")
    record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
                              {"research_owned_path": []})
    record["prompt_file"] = str(tasks / "attested.prompt")
    path = store.create(record, b"prompt")
    worker.supervise(path, {}, 10)
    settled = json.loads(path.read_text())
    assert settled["status"] == expected_status, settled["error"]
    if expected_status == "failed":
        assert settled["error"] == (
            f"claude_model_identity_unverified: expected {claude.model_id(requested)}, attested {attested or 'none'}"
        )
    elif expected_status == "rate_limited":
        assert settled["error"] == "claude: API Error: 529 Overloaded."
    else:
        assert settled["error"] is None
    assert (settled["resolved_model"], settled["resolved_model_known"], settled["resolved_model_source"]) == (
        (attested, True, "claude-stream-json") if attested else ("unknown", False, "pending")
    )
    # Defect: a safeguard switch left no trace of the model that answered (#3160).
    assert settled.get("switched_models") == (list(main_thread) if len(main_thread) > 1 else None)


def _spawn_refused_record(tmp_path, monkeypatch, task_id):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    path = store.record_path(task_id)
    record = {"task_id": task_id, "run_nonce": "n" * 32, "status": "spawning", "pid": None,
              "prompt_file": str(path.with_suffix(".prompt"))}
    spec = TaskSpec(task_id, "codex", "m", None, "read-only", tmp_path, path.with_suffix(".prompt"),
                    path.with_suffix(".result"))
    return spec, record, path


def test_dispatch_ambiguous_scope_start_marks_task_failed(tmp_path, monkeypatch) -> None:
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, "ambiguous-scope")

    def explode(*_args, **_kwargs):
        raise dispatch_isolation.DispatchIsolationError(
            "systemd-run: worker start marker arrived after the startup timeout (2s) "
            "for unit lu-worker-ambiguous-scope; the scope was stopped and will not be relaunched"
        )

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", explode)
    with pytest.raises(admission.LaunchRefused):
        worker.start(spec, record, b"prompt", 60)

    state = json.loads(path.read_text())
    _assert_pre_start_refusal(state, "worker_placement")
    assert state["pid"] is None
    assert state["error"].startswith("dispatch_isolation_failed: ")
    assert "will not be relaunched" in state["error"]


@pytest.mark.parametrize(
    "reason",
    ["inside-driver-scope; systemd-run unavailable", "caller-cgroup-unavailable", "caller-cgroup-unverifiable"],
)
def test_dispatch_fallback_refusal_records_no_worker_started(tmp_path, monkeypatch, reason) -> None:
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, "fallback-refusal")
    refusal = f"fallback-refused: {reason}"
    spawn = Mock(side_effect=dispatch_isolation.DispatchIsolationError(refusal))
    popen = Mock()
    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(admission.LaunchRefused):
        worker.start(spec, record, b"prompt", 60)

    spawn.assert_called_once()
    popen.assert_not_called()
    state = json.loads(path.read_text())
    _assert_pre_start_refusal(state, "worker_placement")
    assert state["pid"] is None
    assert state["error"].startswith("dispatch_fallback_refused: ")
    assert refusal in state["error"]
    assert "ambiguous" not in state["error"]


def test_dispatch_popen_failure_records_worktree_head(tmp_path, monkeypatch) -> None:
    """Ported from tests/test_delegate.py::test_dispatch_popen_failure_records_worktree_head.

    v2 records the worktree head (``head_sha``) when the record is created; a failed spawn keeps it.
    """
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, "popen-head")
    record["head_sha"] = "a" * 40
    monkeypatch.setattr(
        dispatch_isolation, "spawn_detached_worker", Mock(side_effect=FileNotFoundError("no such file"))
    )
    with pytest.raises(admission.LaunchRefused):
        worker.start(spec, record, b"prompt", 60)

    state = json.loads(path.read_text())
    _assert_pre_start_refusal(state, "worker_placement")
    assert state["pid"] is None
    assert state["error"] == "worker_spawn_failed: Popen failed: FileNotFoundError: no such file"
    assert state["head_sha"] == "a" * 40


def _fake_pool(directory, *, current, file_cache, high=21 * 1024**3):
    """Ported from tests/test_dispatch_admission.py::_fake_pool."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "memory.current").write_text(f"{current}\n", encoding="ascii")
    (directory / "memory.high").write_text(f"{high}\n", encoding="ascii")
    (directory / "memory.max").write_text(f"{23 * 1024**3}\n", encoding="ascii")
    (directory / "memory.stat").write_text(f"active_file {file_cache}\ninactive_file 0\n", encoding="ascii")
    return directory


def _full_disk(monkeypatch, *readings):
    """Ported from tests/test_delegate_admission.py::_full_disk."""
    from lu_machinery.orchestration import dispatch_admission

    seen = {"readings": list(readings), "alerts": []}

    def probe():
        values = seen["readings"]
        used = values.pop(0) if len(values) > 1 else values[0]
        used_bytes = int(400 * 1024**3 * used / 100)
        return dispatch_admission.DiskProbe(used_bytes=used_bytes, free_bytes=400 * 1024**3 - used_bytes)

    monkeypatch.setattr(dispatch_admission, "probe_disk", probe)
    monkeypatch.setattr(dispatch_admission, "post_disk_alert", lambda body, _key: seen["alerts"].append(body))
    return seen


def _credit_balance_snapshot():
    """Inlined ports of test_credit_lane::_credit_balance_snapshot, _budget, _live and _codex."""
    from datetime import UTC, datetime

    codex = {
        "status": "near_cap", "remaining_pct": 1.0, "burn_pct_7d": 99.0,
        "freshness": "fresh", "age_s": 60.0, "eligible": True, "health": {"healthy": True},
        "credit_balance": 62500.0, "reset_credits": None,
        "runtime": {"headroom_blocked": False, "rate_limited": 0},
        "codexbar": {
            "weekly_used_pct": 99.0, "weekly_remaining_pct": 1.0,
            "weekly_resets_at": "2026-10-03T17:00:00+00:00", "will_last_to_reset": False,
            "pace_summary": "13% in deficit", "freshness": "fresh", "age_s": 60.0, "stale": False,
            "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        },
    }
    return {
        "agents": {"codex": codex}, "api_accounts": {}, "diagnostics": {"stale": False},
        "recommendation": {"primary_agent_for_code": "codex", "rationale": "", "warnings": []},
    }


# D5 ports of legacy admission contracts; originals remain untouched.
@pytest.fixture
def admission_dispatch(sandbox, monkeypatch):
    """Ported setup from test_delegate_admission::_stub_worktree and credit_lane::dispatch_env."""
    from lu_machinery.dispatcher import cli

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(sandbox.repo))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(sandbox.repo))
    monkeypatch.setattr(git, "machinery_path", lambda _rel: sandbox.repo / "lu_machinery/config/fleet_repos.yaml")
    spawned = []

    def start(spec, record, prompt, hard_timeout):
        store.create(record, prompt)
        record.update(pid=os.getpid(), process_start=worker._identity(os.getpid()))
        store.replace(record)
        spawned.append(record)

    monkeypatch.setattr(worker, "start", start)

    def dispatch(*flags, model="echo", mode="workspace-write", task_id="adm-worker"):
        return cli.main(["dispatch", "--agent", "sol", "--model", model, "--mode", mode,
                         "--task-id", task_id, "--prompt", "Map the parser flags.", *flags])

    yield SimpleNamespace(dispatch=dispatch, box=sandbox, spawned=spawned)
    # The fake supervisor is this test process; release its records before sandbox cancellation.
    for path in sandbox.tasks.glob("*.json"):
        record = json.loads(path.read_text())
        if record.get("pid") == os.getpid():
            record["status"] = "done"
            store.replace(record, path)


def test_dispatch_refuses_a_write_worker_at_the_cap_with_one_line(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_dispatch_refuses_a_write_worker_at_the_cap_with_one_line."""
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    assert admission_dispatch.dispatch("--dry-run") == 3
    refusal = [line for line in capsys.readouterr().err.splitlines() if "admission" in line]
    assert refusal == [
        "❌ dispatch admission refused for a workspace-write worker: live write workers 0/0 reached the cap "
        "(DISPATCH_MAX_LIVE_WRITE_WORKERS=0); 0 writers here, 0 placed elsewhere; meter codex:a: live write workers 0/2 "
        "(effective cap 2, telemetry=unavailable:unreachable), launch interval 30s. "
        "Wait for a worker to finish or for the host to recover, raise the "
        'threshold through the named environment variable, or pass --force-admission "<reason>" to override.'
    ]
    assert not (admission_dispatch.box.tasks / "adm-worker.json").exists()


def test_read_only_dispatch_skips_the_write_cap_but_records_the_pool_check(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_read_only_dispatch_is_exempt; #2107 adds the pool check."""
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    assert admission_dispatch.dispatch(mode="read-only") == 0
    summary = capsys.readouterr().err
    assert "dispatch admission: admitted — mode read-only:" in summary
    assert "load 0.00 per CPU" in summary and "pool check" in summary
    admission = store.read("adm-worker")["admission"]
    assert admission["admitted"] is True and admission["live_workers"] == 0


@pytest.fixture
def write_scaler(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    from lu_machinery.dispatcher import host_admission
    from lu_machinery.orchestration import dispatch_admission as admission

    tasks = tmp_path / "scaler-tasks"
    deploy_env = tmp_path / "dispatch-admission.env"
    deploy_env.write_text(
        "DISPATCH_WRITE_SCALER_FLOOR=1\nDISPATCH_WRITE_SCALER_CEILING=4\nDISPATCH_WRITE_SCALER_CADENCE_S=30\n",
        encoding="ascii",
    )
    monkeypatch.setenv("DISPATCH_ADMISSION_ENV_FILE", str(deploy_env))
    for name in ("DISPATCH_MAX_LIVE_WRITE_WORKERS", "DISPATCH_WRITE_SCALER_FLOOR",
                 "DISPATCH_WRITE_SCALER_CEILING", "DISPATCH_WRITE_SCALER_CADENCE_S"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DISPATCH_MAX_LOAD_PER_CPU", "1")
    monkeypatch.setenv("DISPATCH_MIN_MEM_AVAILABLE_GIB", "8.5")
    monkeypatch.setenv("DISPATCH_WORKER_MEM_RESERVE_MATRIX_GIB", '{"codex:workspace-write": 2.5}')
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    pool = _fake_pool(tmp_path / "scaler-pool", current=2 * 1024**3, file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    _full_disk(monkeypatch, 50.0)
    proc = tmp_path / "scaler-proc"
    (proc / "pressure").mkdir(parents=True)
    (proc / "pressure" / "memory").write_text(
        "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        encoding="ascii",
    )
    monkeypatch.setattr(admission, "PROC_ROOT", proc)
    journal = tmp_path / "scaler-journal"
    monkeypatch.setenv("DISPATCH_PSI_SHADOW_DIR", str(journal))
    inputs = SimpleNamespace(mem_gib=24, load=0.25, load5=0.25, avg10=2, avg300=2, pool=pool, sample_delay=0)
    epoch = datetime.now(UTC)
    clock = epoch
    elapsed = 0.0
    mono = 0.0

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    def probe_host():
        # The delay lands inside the sample, after admission starts its collection timer.
        nonlocal elapsed
        elapsed += inputs.sample_delay
        return admission.HostProbe(
            mem_available_bytes=None if inputs.mem_gib is None else inputs.mem_gib * 1024**3,
            load1=None if inputs.load is None else inputs.load * 8, cpu_count=8, proc_available=True,
            load5=None if inputs.load5 is None else inputs.load5 * 8,
        )

    real_time = admission.time
    monkeypatch.setattr(admission, "time", SimpleNamespace(
        monotonic=lambda: 1000.0 + mono + elapsed, time=real_time.time, sleep=real_time.sleep,
    ))
    monkeypatch.setattr(admission, "datetime", Clock)
    monkeypatch.setattr(admission, "slice_usage_clause", lambda: None)
    monkeypatch.setattr(admission, "probe_host", probe_host)

    def at(seconds, *, dry_run=False, mode="workspace-write", monotonic=None):
        # The monotonic clock follows the wall clock unless a test steps the wall clock alone.
        nonlocal clock, mono
        clock = epoch + timedelta(seconds=seconds)
        mono = seconds if monotonic is None else monotonic
        cpu = proc / "pressure" / "cpu"
        cpu.write_text(f"some avg10={inputs.avg10} avg60=2 avg300={inputs.avg300} total=1\n", encoding="ascii")
        try:
            return host_admission.check(mode, dry_run=dry_run, disk_guard=True).to_record()
        except host_admission.Refused as exc:
            return exc.admission_record

    def occupy(count):
        tasks.mkdir(exist_ok=True)
        for path in tasks.glob("scaler-fixture-writer-*.json"):
            path.unlink()
        for index in range(count):
            store.replace(dict(
                schema_version=2, task_id=f"scaler-fixture-writer-{index}", agent="codex",
                status="running", mode="workspace-write", pid=os.getpid(), process_start=worker._identity(os.getpid()),
            ))

    return SimpleNamespace(
        at=at, occupy=occupy, inputs=inputs, tasks=tasks, config=deploy_env, journal=journal,
        state=tasks / admission.WRITE_SCALER_STATE_NAME,
    )


def test_write_limit_cannot_rise_without_sustained_headroom(write_scaler):
    from lu_machinery.dispatcher import host_admission

    at = write_scaler.at
    write_scaler.inputs.load5 = 0.8  # Current readings are calm; the kernel's 5-minute load is not.
    assert at(0)["max_live_write_workers"] == 1
    initial = host_admission.evaluate("workspace-write", sweep=False)
    with host_admission.reserve("scaler-worker", "workspace-write", initial, agent="codex", disk_guard=lambda: True):
        for t in (0, 29, 30, 59):
            refused = at(t)
            assert not refused["admitted"] and refused["max_live_write_workers"] == 1
            assert "live write workers 1/1 reached the cap" in refused["failures"][0]
            assert refused["write_scaler"]["reason"] == "hysteresis"
        write_scaler.inputs.load5 = 0.25
        assert at(60, dry_run=True)["max_live_write_workers"] == 1
        decision = at(60)
        assert decision["admitted"] and decision["live_write_workers"] == 1
    assert decision["max_live_write_workers"] == 2
    change = decision["write_scaler"]
    assert change["previous_limit"] == 1 and change["limit"] == 2
    assert change["changed"] is True and change["reason"] == "headroom"
    assert change["inputs"]["pool_committed_gib"] == 4.5
    assert (change["inputs"]["load5_per_cpu"], change["inputs"]["cpu_psi_avg300"]) == (0.25, 2)
    assert json.loads(write_scaler.state.read_text())["last_change"] == change
    assert any(
        json.loads(line).get("write_scaler") == change
        for path in write_scaler.journal.glob("*.jsonl")
        for line in path.read_text().splitlines()
    )
    legacy = json.loads(write_scaler.state.read_text())
    del legacy["changed_mono"]  # A change recorded before the stamp existed waits two cadences from now.
    write_scaler.state.write_text(json.dumps(legacy))
    write_scaler.occupy(2)
    assert [at(t)["max_live_write_workers"] for t in (61, 120, 121)] == [2, 2, 3]
    write_scaler.occupy(1)
    assert at(150)["write_scaler"]["reason"] == "capacity_available"
    write_scaler.occupy(3)
    assert [at(t)["max_live_write_workers"] for t in (151, 180, 181)] == [3, 3, 4]
    write_scaler.occupy(4)
    assert [at(t)["max_live_write_workers"] for t in (240, 300)] == [4, 4]


@pytest.mark.parametrize("pressure", ["load", "soft_load", "psi", "memory", "pool", "pool_limit", "disk"])
def test_write_limit_drops_on_pressure(write_scaler, monkeypatch, pressure):
    at = write_scaler.at
    write_scaler.occupy(4)
    for t in range(0, 181, 30):
        at(t)
    write_scaler.occupy(0)
    if pressure == "load":
        write_scaler.inputs.load = 2
    elif pressure == "soft_load":
        write_scaler.inputs.load = 0.9
    elif pressure == "psi":
        write_scaler.inputs.avg10 = 50
    elif pressure == "memory":
        write_scaler.inputs.mem_gib = 1
    elif pressure == "pool":
        (write_scaler.inputs.pool / "memory.current").write_text(f"{20 * 1024**3}\n", encoding="ascii")
    elif pressure == "pool_limit":
        (write_scaler.inputs.pool / "memory.high").write_text(f"{1024**3}\n", encoding="ascii")
    else:
        _full_disk(monkeypatch, 95.0)
    decreased = at(181)
    assert decreased["max_live_write_workers"] == 2
    assert decreased["write_scaler"]["reason"] == "pressure"
    assert decreased["admitted"] is (pressure in {"psi", "soft_load"})
    assert at(181)["max_live_write_workers"] == 2
    assert at(211)["max_live_write_workers"] == 1


def test_write_limit_cannot_oscillate_inside_the_hysteresis_band(write_scaler):
    at = write_scaler.at
    write_scaler.occupy(3)
    assert [at(t)["max_live_write_workers"] for t in (0, 60)] == [2, 3]
    for t, psi in ((150, 25), (180, 40), (210, 30), (240, 25)):
        write_scaler.inputs.avg10 = psi
        assert at(t)["max_live_write_workers"] == 3
    write_scaler.inputs.avg10 = 2
    write_scaler.inputs.load = 0.8
    assert [at(t)["max_live_write_workers"] for t in (270, 300)] == [3, 3]
    write_scaler.inputs.load = 0.25
    write_scaler.inputs.avg300 = 22
    assert [at(t)["max_live_write_workers"] for t in (330, 360)] == [3, 3]


def test_write_limit_rises_with_disk_in_alert_band_across_sparse_attempts(write_scaler, monkeypatch):
    """Defect classes: the disk alert watermark blocking scale-up, and scale-up that needs
    dispatch attempts at least one cadence apart to observe recovery (#2355)."""
    at = write_scaler.at
    write_scaler.occupy(3)
    _full_disk(monkeypatch, 85.0)
    write_scaler.inputs.load5 = 0.8
    assert at(0)["write_scaler"]["reason"] == "hysteresis"
    write_scaler.inputs.load5 = 0.25
    raised = at(600)  # One sample long after the last: the kernel's windows carry the evidence.
    assert raised["max_live_write_workers"] == 2
    assert raised["write_scaler"]["reason"] == "headroom" and raised["write_scaler"]["changed"] is True
    assert raised["write_scaler"]["inputs"]["disk_used_percent"] == 85.0
    _full_disk(monkeypatch, 90.0)
    assert at(1200)["write_scaler"]["reason"] == "pressure"


@pytest.mark.parametrize("missing", ["load", "memory", "psi", "pool", "disk", "clock_regressed", "slow_sample"])
def test_write_limit_cannot_rise_with_missing_or_stale_signals(write_scaler, monkeypatch, missing):
    at = write_scaler.at
    write_scaler.occupy(3)
    assert [at(t)["max_live_write_workers"] for t in (0, 30)] == [2, 2]
    if missing == "load":
        write_scaler.inputs.load = None
    elif missing == "memory":
        write_scaler.inputs.mem_gib = None
    elif missing == "psi":
        write_scaler.inputs.avg10 = "nan"
        write_scaler.inputs.load = 2  # A separate pressure signal cannot override the missing input.
    elif missing == "pool":
        (write_scaler.inputs.pool / "memory.current").unlink()
    elif missing == "disk":
        from lu_machinery.orchestration import dispatch_admission as admission

        monkeypatch.setattr(admission, "probe_disk", lambda: admission.DiskProbe(skipped="test"))
    elif missing == "slow_sample":
        write_scaler.inputs.sample_delay = 120
    decision = at(-100, monotonic=31) if missing == "clock_regressed" else at(120)
    assert decision["max_live_write_workers"] == 2
    expected = {"slow_sample": "signal_stale", "clock_regressed": "signal_stale"}.get(missing, "signal_missing")
    assert decision["write_scaler"]["reason"] == expected
    if missing == "clock_regressed":  # A wall clock rolled back past the last change and corrected
        assert at(32)["max_live_write_workers"] == 2  # does not shorten the rise spacing.
        # A reboot restarts the monotonic clock below the stored stamp: the uptime bounds the spacing.
        assert [at(t, monotonic=m)["max_live_write_workers"] for t, m in ((33, -950), (34, -940))] == [2, 3]
        # After another reboot the uptime keeps counting once it passes the stored stamp (60 s).
        assert [at(t, monotonic=m)["max_live_write_workers"] for t, m in ((35, -950), (36, -939))] == [3, 4]


@pytest.mark.parametrize("source", ["deployment", "process"])
def test_fixed_write_limit_override_wins_over_scaler(write_scaler, monkeypatch, source):
    assert write_scaler.at(0)["max_live_write_workers"] == 1
    previous = write_scaler.state.read_bytes()
    if source == "deployment":
        with write_scaler.config.open("a", encoding="ascii") as config:
            config.write("DISPATCH_MAX_LIVE_WRITE_WORKERS=0\n")
    else:
        monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    decision = write_scaler.at(30)
    assert not decision["admitted"]
    assert decision["max_live_write_workers"] == 0
    assert "write_scaler" not in decision
    assert write_scaler.state.read_bytes() == previous


@pytest.mark.parametrize("gate,cause,rc", [
    ("boundary", "boundary_refusal", 2),
    ("headroom", "headroom", 3),
])
def test_pre_start_checks_do_not_reserve_a_worker(tmp_path, monkeypatch, gate, cause, rc):
    """A missing boundary or exhausted runtime meter used to be caught after reserving a worker."""
    from lu_machinery.agent_runtime import codex_accounts
    from lu_machinery.dispatcher import agy_sandbox, cli, headroom, host_admission

    def forbidden(*_args, **_kwargs):
        pytest.fail("admission allocated a hold or worktree for a refused task")

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(git, "resolve_repo", lambda _repo: (tmp_path, {"key": "public", "github": "fixture/repo"}))
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_kw: (tmp_path / "planned", "fixture", "1" * 40))
    monkeypatch.setattr(codex_accounts, "codex_account_env", lambda _label, env: dict(env))
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_kw: None)

    def check_credit(agent, model, codex_account):
        assert (agent, model, codex_account) == ("codex", CURRENT_SOL, "b-sub")

    monkeypatch.setattr(host_admission, "check_credit", check_credit)
    monkeypatch.setattr(host_admission, "check", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "reserve", forbidden)
    monkeypatch.setattr(git, "create_worktree", forbidden)
    monkeypatch.setattr(worker, "start", forbidden)
    if gate == "boundary":
        monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: "fixture boundary is unavailable")
    else:
        def refused(agent, model, *, codex_account, agy_account=None):
            assert codex_account == "b-sub" and agy_account is None
            raise headroom.RateLimitedError(agent, model, "fixture headroom exhausted")

        monkeypatch.setattr(headroom, "check_runtime", refused)
    args = ["dispatch", "--agent", "codex", "--codex-account", "b", "--model", CURRENT_SOL, "--mode", "read-only",
            "--task-id", "adm-worker", "--prompt", "Fixture prompt"]
    assert cli.main(args) == rc
    refused = _admission_refusal("adm-worker")
    _assert_pre_start_refusal(refused, cause)
    if gate == "boundary":
        from lu_machinery.telemetry.emit import settlement_event

        event = settlement_event(refused, repos={})
        assert (event["refusal_reason"], event["refusal_stage"], event["refusal_retryable"]) == (
            "native_boundary", "dispatch_boundary", False,
        )
    assert store.read("adm-worker", missing_ok=True) is None
    assert not (tmp_path / "planned").exists()
    # A later invocation with the same id can reach reservation when its original gate clears.
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(headroom, "check_runtime", lambda *_a, **_kw: None)
    calls = []

    def reached_reservation(task_id, *_args, **_kwargs):
        calls.append(task_id)
        raise host_admission.Refused("fixture reservation reached", 3)

    monkeypatch.setattr(host_admission, "reserve", reached_reservation)
    assert cli.main(args) == 3
    assert calls == ["adm-worker"]


def test_full_shared_pool_refuses_a_write_worker(admission_dispatch, tmp_path, monkeypatch, capsys):
    """Ported from tests/test_dispatch_admission.py::test_full_shared_pool_refuses_a_write_worker."""

    pool = _fake_pool(tmp_path / "lu.slice", current=21 * 1024**3, file_cache=1024**3 // 2)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    assert admission_dispatch.dispatch() == 3
    assert ("lu.slice committed memory 20.5 GiB (non-cache use 20.5 GiB plus 0.0 GiB of reserves not yet used by "
            "0 live worker(s) of every mode; 0 unmeasured, 0 decayed) plus a 2.5 GiB worker reserve "
            "(codex:workspace-write) exceeds MemoryHigh 21.0 GiB less 3.5 GiB read-only headroom "
            "(DISPATCH_WRITE_ADMISSION_HEADROOM_GIB=3.5, DISPATCH_WORKER_MEM_RESERVE_GIB=2.5)") in capsys.readouterr().err
    assert not admission_dispatch.spawned
    assert not (admission_dispatch.box.repo / ".worktrees").exists()
    _assert_pre_start_refusal(_admission_refusal("adm-worker"), "admission_capacity")


def test_file_cache_does_not_count_against_the_pool(admission_dispatch, tmp_path, monkeypatch, capsys):
    """Ported from tests/test_dispatch_admission.py::test_file_cache_does_not_count_against_the_pool."""

    pool = _fake_pool(tmp_path / "lu.slice", current=28 * 1024**3, file_cache=14 * 1024**3)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    assert admission_dispatch.dispatch() == 0
    assert "lu.slice 14.0/21.0 GiB non-cache (+14.0 GiB file cache; worker reserve 2.5 GiB)" in capsys.readouterr().err
    record = store.read("adm-worker")
    assert record["admission"]["pool_nonreclaimable_gib"] == 14.0
    assert record["admission"]["pool_file_cache_gib"] == 14.0
    assert record["admission"]["pool_limit_gib"] == 21.0


def test_locked_recheck_refuses_a_dispatch_that_lost_the_race(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_locked_recheck_refuses_a_dispatch_that_lost_the_race."""
    import io
    import urllib.error
    from datetime import UTC, datetime

    from lu_machinery.dispatcher import host_admission as admission
    from lu_machinery.dispatcher import pool_selector
    from lu_machinery.orchestration import dispatch_admission

    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "1")
    real_evaluate = admission.evaluate
    calls = []

    def evaluate_after_competitor(mode, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            record = dict(schema_version=2, task_id="competitor", status="running", mode="workspace-write",
                          pid=os.getpid(), process_start=worker._identity(os.getpid()))
            store.replace(record)
        return real_evaluate(mode, **kwargs)

    monkeypatch.setattr(admission, "evaluate", evaluate_after_competitor)
    monkeypatch.setattr(git, "create_worktree", lambda *_a, **_k: pytest.fail("must not create a worktree"))
    assert admission_dispatch.dispatch() == 3
    assert len(calls) == 2
    err = capsys.readouterr().err
    assert "live write workers 1/1 reached the cap" in err
    assert "telemetry=unavailable:unreachable" in err
    assert not admission_dispatch.spawned
    refused_record = _admission_refusal("adm-worker")
    _assert_pre_start_refusal(refused_record, "admission_capacity")
    _assert_capacity_diagnostic(refused_record, "host_capacity", True)
    assert refused_record["admission"]["meter"] == "codex:a"
    assert refused_record["admission"]["meter_effective_cap"] == 2
    assert refused_record["admission"]["meter_telemetry"] == "unavailable:unreachable"
    assert dispatch_admission.scan_task_records(admission_dispatch.box.tasks).live_task_ids == ("competitor",)

    # Locked recheck also enforces the reduced unknown cap when telemetry degrades between check and reserve.
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "10")
    monkeypatch.setenv("DISPATCH_MIN_METER_LAUNCH_INTERVAL_S", "0")
    monkeypatch.setattr(admission, "evaluate", real_evaluate)
    for idx in range(2):
        store.replace(dict(schema_version=2, task_id=f"meter-live-{idx}", agent="codex", status="running",
                           mode="workspace-write", pid=os.getpid(), process_start=worker._identity(os.getpid())))
    reads = {"n": 0}
    now_iso = datetime.now(UTC).isoformat()

    def degrading_budget():
        reads["n"] += 1
        # The account choice and the first check share the first read (#3334). The reservation asks again.
        if reads["n"] == 1:
            return {"generated_at": now_iso,
                    "codex_accounts": {"codex:a": {"status": "cool", "freshness": "fresh", "age_s": 5, "remaining_pct": 80}}}
        raise urllib.error.HTTPError("http://127.0.0.1:8765/api/state/routing-budget", 403, "Forbidden", {}, io.BytesIO())

    monkeypatch.setattr(pool_selector, "read_budget", degrading_budget)
    assert admission_dispatch.dispatch(task_id="adm-degraded") == 3
    err = capsys.readouterr().err
    assert "effective cap 8, telemetry=fresh" in err
    assert "effective cap 2, telemetry=unavailable:http_403" in err
    assert "subscription_meter_defer=cap" in err
    degraded_refusal = _admission_refusal("adm-degraded")
    _assert_pre_start_refusal(degraded_refusal, "admission_capacity")
    _assert_capacity_diagnostic(degraded_refusal, "subscription_capacity", True)
    assert degraded_refusal["admission"]["meter_telemetry"] == "unavailable:http_403"
    assert degraded_refusal["admission"]["meter_effective_cap"] == 2
    assert degraded_refusal["admission"]["meter_defer"] == "cap"


def test_admitted_dispatch_holds_its_slot_while_the_worktree_is_created(admission_dispatch, monkeypatch):
    """Ported from tests/test_delegate_admission.py::test_admitted_dispatch_holds_its_slot_while_the_worktree_is_created."""
    from lu_machinery.guardrails.delegate_ownership import _task_still_active
    from lu_machinery.orchestration import dispatch_admission

    seen = {}
    create = git.create_worktree

    def create_worktree(*args, **kwargs):
        held = store.read("adm-worker")
        seen["record"] = held
        seen["live"] = dispatch_admission.scan_task_records(admission_dispatch.box.tasks).live_task_ids
        assert _task_still_active("adm-worker", os.getpid(), admission_dispatch.box.tasks, created_at=0)
        assert [state["task_id"] for _, state in dispatch_admission.iter_active_records(
            admission_dispatch.box.tasks)] == ["adm-worker"]
        return create(*args, **kwargs)

    monkeypatch.setattr(git, "create_worktree", create_worktree)
    assert admission_dispatch.dispatch() == 0
    held = seen["record"]
    assert held["status"] == "spawning" and held["pid"] is None and held["mode"] == "workspace-write"
    assert held[dispatch_admission.ADMISSION_HOLD_KEY]["owner_pid"] == os.getpid()
    assert seen["live"] == ("adm-worker",)
    final = store.read("adm-worker")
    assert dispatch_admission.ADMISSION_HOLD_KEY not in final
    assert final["run_nonce"] == held["run_nonce"]
    assert final["admission"] == held["admission"]


@pytest.mark.parametrize("handed_off", [False, True])
def test_dispatch_that_stops_after_admission_settles_only_its_setup_hold(admission_dispatch, monkeypatch, capsys, handed_off):
    """An unused hold is released, but a published task must survive a PID-less handoff fault (#490)."""
    def disappear(*_args, **_kwargs):
        assert store.read("adm-worker")["admission_hold"]
        raise ValueError("worktree disappeared before its task record was published")

    if handed_off:
        # Creation/cleanup may leave no tree by the time setup unwinds. The full task record is still
        # authoritative after store.create has taken over the hold, even before it acquires a PID.
        monkeypatch.setattr(git, "create_worktree", lambda *_a, **_k: None)
        def start(spec, record, prompt, timeout):
            store.create(record, prompt)
            disappear()
        monkeypatch.setattr(worker, "start", start)
    else:
        monkeypatch.setattr(git, "create_worktree", disappear)
    assert admission_dispatch.dispatch() == 2
    assert "disappeared before its task record was published" in capsys.readouterr().err
    assert not admission_dispatch.spawned
    record = store.read("adm-worker", missing_ok=True)
    if handed_off:
        assert record["prompt_file"]
        assert record["pid"] is None
        assert record["worktree_branch"] == "codex/adm-worker"
    else:
        assert record is None
        _assert_pre_start_refusal(_admission_refusal("adm-worker"), "setup_refusal")


def test_admission_marks_a_record_whose_dispatcher_died_crashed(admission_dispatch):
    """Ported from tests/test_delegate_admission.py::test_admission_marks_a_record_whose_dispatcher_died_crashed."""
    from lu_machinery.dispatcher import host_admission as admission
    from lu_machinery.orchestration import dispatch_admission
    from tests.worktree_prep_helpers import exited_process_identity

    pid, start = exited_process_identity()
    record = dict(schema_version=2, task_id="orphan", run_nonce="nonce-orphan", status="spawning", pid=None,
                  mode="workspace-write", started_at=store.now(),
                  admission_hold=dict(run_nonce="nonce-orphan", owner_pid=pid, owner_start=start))
    admission_dispatch.box.tasks.mkdir(exist_ok=True)
    store.replace(record)
    decision = admission.evaluate("workspace-write", sweep=True)
    assert decision.live_task_ids == ()
    assert decision.dead_task_ids == ("orphan",)
    healed = store.read("orphan")
    assert healed["status"] == "crashed"
    assert healed["returncode_reason"] == dispatch_admission.ORPHANED_HOLD_REASON
    assert "marked crashed by admission probe" in healed["stderr_excerpt"]
    assert "admission_hold" not in healed


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
@pytest.mark.parametrize("stage", ["attributed", "mkdir", "add", "sparse", "reset", "creator", "provision", "handback"])
def test_dispatcher_killed_while_provisioning_its_worktree_leaves_it_removable(sandbox, monkeypatch, mode, stage):
    """Defect class: an orphaned worktree. A dispatcher SIGKILLed after ``git worktree add``, while its record
    still said ``spawning``, left a crashed record that named no worktree, so the guarded remover refused the
    tree forever.

    Defect class (#2252): a task id whose run never spawned a worker is consumed forever, or a relaunch runs over a
    reserved tree that still exists. The same ``--task-id`` dispatches again once settlement removes the tree and its
    branch, and refuses while a dirty or half-created tree, or a branch left by a hand removal, remains."""
    from lu_machinery.dispatcher import host_admission as admission
    from lu_machinery.orchestration import dispatch_admission

    # The remover reads the records of the checkout that controls the tree, so keep them there.
    tasks = sandbox.repo / "batch_state" / "tasks"
    sandbox.env["LU_TASKS_DIR"] = str(tasks)
    for name, value in (("LU_TASKS_DIR", tasks), ("LU_STATE_ROOT", sandbox.repo), ("LU_PRODUCT_ROOT", sandbox.repo),
                        ("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", sandbox.repo)):
        monkeypatch.setenv(name, str(value))
    # The fault fires only while this file exists, so a later dispatch of the same id can run clean.
    fault = sandbox.repo.parent / "dispatch-fault"
    fault.touch()
    # The same-id dispatches below follow at once on one write meter; its launch cadence is not under test.
    sandbox.env["DISPATCH_MIN_METER_LAUNCH_INTERVAL_S"] = "0"
    # The child actually dies. No exception handler or finally can preserve its attribution for it.
    with (sandbox.repo / "lu_machinery/dispatcher/git.py").open("a") as overlay:
        overlay.write(f'''

from lu_machinery.dispatcher import store as _fault_store
from lu_machinery.orchestration import worktree_claims as _fault_claims
_fault_stage = {stage!r} if Path({str(fault)!r}).exists() else None
def _die():
    import signal
    os.kill(os.getpid(), signal.SIGKILL)
_original_attribute = _fault_store.attribute_hold
def _attribute(*args, **kwargs):
    _original_attribute(*args, **kwargs)
    if _fault_stage == "attributed":
        _die()
_fault_store.attribute_hold = _attribute
_original_mkdir = Path.mkdir
def _mkdir(self, *args, **kwargs):
    result = _original_mkdir(self, *args, **kwargs)
    if _fault_stage == "mkdir" and self.name == "killed":
        _die()
    return result
Path.mkdir = _mkdir
_original_git = _git
def _git(where, *args, **kwargs):
    result = _original_git(where, *args, **kwargs)
    if (_fault_stage == "add" and args[:2] == ("worktree", "add")
            or _fault_stage == "sparse" and args[:1] == ("sparse-checkout",)
            or _fault_stage == "reset" and args[:1] == ("reset",)):
        _die()
    return result
_original_creator = _fault_claims.publish_helper_creator
def _creator(*args, **kwargs):
    _original_creator(*args, **kwargs)
    if _fault_stage == "creator":
        _die()
_fault_claims.publish_helper_creator = _creator
_original_provision = site_deps.provision
def _provision(*args, **kwargs):
    if _fault_stage == "provision":
        _die()
    _original_provision(*args, **kwargs)
    if _fault_stage == "handback":
        _die()
site_deps.provision = _provision
''')
    sandbox.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", mode,
                "--task-id", "killed", "--prompt", "literal final response", expected=-signal.SIGKILL)
    tree = sandbox.repo / ".worktrees/dispatch/codex/killed"
    orphan = store.read("killed")
    assert orphan["status"] == "spawning" and orphan["pid"] is None and orphan["admission_hold"]
    assert (orphan["worktree_path"], orphan["worktree_branch"]) == (str(tree), "codex/killed")

    assert admission.evaluate("workspace-write", sweep=True).dead_task_ids == ("killed",)
    crashed = store.read("killed")
    assert crashed["status"] == "crashed"
    assert crashed["returncode_reason"] == dispatch_admission.ORPHANED_HOLD_REASON
    assert (crashed["worktree_path"], crashed["worktree_branch"]) == (str(tree), "codex/killed")

    def relaunch(expected):
        return sandbox.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", mode,
                           "--task-id", "killed", "--prompt", "literal final response", expected=expected)

    def superseded():
        return sorted(json.loads(path.read_text())["run_nonce"] for path in tasks.glob("killed.*.archived.json"))

    if stage == "attributed":
        assert not tree.exists()
    elif stage == "mkdir":
        assert tree.is_dir() and list(tree.iterdir()) == []
    else:
        assert (tree / ".git").is_file()
    if stage in {"mkdir", "add", "sparse"}:
        # An empty reservation or an incomplete checkout remains attributed; the existing dirty-tree safety rule
        # still applies, so the id is not dispatched again over it.
        fault.unlink()
        refused = relaunch(2)
        assert "task_id_relaunch_refused" in refused.stderr and str(tree) in refused.stderr
        assert store.read("killed")["run_nonce"] == crashed["run_nonce"]
        assert superseded() == [] and tree.is_dir()
        return

    if stage != "attributed":
        removal = subprocess.run(
            [sandbox.python, "-m", "lu_machinery.orchestration.worktree_claims", "remove", str(tree),
             "--owner-task-id", "killed", "--reason", "crashed dispatch cleanup"],
            cwd=sandbox.repo, env=sandbox.env, text=True, capture_output=True, timeout=60,
        )
        assert removal.returncode == 0, (removal.stdout, removal.stderr)
        assert not tree.exists()
        # The hand removal leaves the run's branch. Its name was recorded before git created it, so it proves no
        # ownership: the relaunch refuses, the record stays, and the branch is a person's to delete.
        refused = relaunch(2)
        assert "task_id_relaunch_refused" in refused.stderr and "codex/killed" in refused.stderr
        assert store.read("killed")["run_nonce"] == crashed["run_nonce"] and superseded() == []
        subprocess.run(["git", "-C", str(sandbox.repo), "branch", "-D", "codex/killed"],
                       check=True, capture_output=True, timeout=30)

    # The id dispatches again, and that run dies at the same stage. The next same-id dispatch marks its hold
    # crashed, settles its tree and branch, and starts a worker.
    relaunch(-signal.SIGKILL)
    second = store.read("killed")
    assert second["status"] == "spawning" and second["pid"] is None
    assert second["run_nonce"] != crashed["run_nonce"]
    assert superseded() == [crashed["run_nonce"]]
    fault.unlink()
    task_id, nonce = relaunch(0).stdout.splitlines()
    assert task_id == "killed" and nonce not in {crashed["run_nonce"], second["run_nonce"]}
    assert superseded() == sorted([crashed["run_nonce"], second["run_nonce"]])
    third = json.loads(sandbox.cli("status", "killed").stdout)
    assert third["run_nonce"] == nonce and third.get("pid")


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
@pytest.mark.parametrize("stage", ["attributed", "mkdir", "add", "sparse", "reset", "creator", "provision", "record"])
def test_creation_exception_settles_hold_and_preserves_worktree_attribution(admission_dispatch, monkeypatch, mode, stage):
    """An unwound creation must keep its attribution when any tree survives (#490)."""
    from pathlib import Path

    from lu_machinery.orchestration import worktree_claims

    tree = admission_dispatch.box.repo / ".worktrees/dispatch/codex/adm-worker"

    def stop():
        raise ValueError("injected creation fault")

    original_attribute = store.attribute_hold
    def attribute(*args, **kwargs):
        original_attribute(*args, **kwargs)
        if stage == "attributed":
            stop()
    monkeypatch.setattr(store, "attribute_hold", attribute)
    original_mkdir = Path.mkdir
    def mkdir(path, *args, **kwargs):
        result = original_mkdir(path, *args, **kwargs)
        if stage == "mkdir" and path == tree:
            stop()
        return result
    monkeypatch.setattr(Path, "mkdir", mkdir)
    original_git = git._git
    def fault_git(where, *args, **kwargs):
        result = original_git(where, *args, **kwargs)
        if ((stage == "add" and args[:2] == ("worktree", "add"))
                or (stage == "sparse" and args[:1] == ("sparse-checkout",))
                or (stage == "reset" and args[:1] == ("reset",))):
            stop()
        return result
    monkeypatch.setattr(git, "_git", fault_git)
    if stage == "creator":
        monkeypatch.setattr(worktree_claims, "publish_helper_creator", lambda *_a, **_k: stop())
    if stage == "provision":
        monkeypatch.setattr(git.site_deps, "provision", lambda *_a, **_k: stop())
    if stage == "record":
        monkeypatch.setattr(store, "new_record", lambda *_a, **_k: stop())
    assert admission_dispatch.dispatch(mode=mode) == 2
    assert not admission_dispatch.spawned
    record = store.read("adm-worker", missing_ok=True)
    if stage == "attributed":
        assert not tree.exists()
        assert record is None
        _assert_pre_start_refusal(_admission_refusal("adm-worker"), "setup_refusal")
    else:
        _assert_pre_start_refusal(record, "setup_refusal")
        assert tree.exists()
        assert record["worktree_path"] == str(tree)
        assert record["worktree_branch"] == "codex/adm-worker"


@pytest.mark.parametrize("state", ["absent", "dangling", "unreadable"])
def test_creation_hold_requires_proven_absence_to_release(admission_dispatch, monkeypatch, state):
    """A false exists() from a dangling link or failed stat must not discard attribution (#490)."""
    from pathlib import Path

    from lu_machinery.dispatcher import host_admission

    tree = admission_dispatch.box.repo / "reserved"
    decision = host_admission.evaluate("read-only", sweep=False)
    with host_admission.reserve("probe", "read-only", decision, agent="codex", disk_guard=lambda: False) as hold:
        store.attribute_hold(hold, {"worktree_path": str(tree)})
        if state == "dangling":
            tree.symlink_to("missing")
        elif state == "unreadable":
            original = Path.lstat
            def lstat(path, *args, **kwargs):
                if path == tree:
                    raise PermissionError("injected lookup failure")
                return original(path, *args, **kwargs)
            monkeypatch.setattr(Path, "lstat", lstat)
    record = store.read("probe", missing_ok=True)
    if state == "absent":
        assert record is None
    else:
        assert record["worktree_path"] == str(tree)
        assert record["run_nonce"] == hold["run_nonce"]


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-5-codex", "claude-opus-5-6"])
def test_admission_refuses_off_allowlist_model_on_credit_balance_lane(admission_dispatch, monkeypatch, capsys, model):
    """Ported from tests/test_credit_lane.py::test_admission_refuses_off_allowlist_model_on_credit_balance_lane."""
    from lu_machinery.fleet import credit_lane

    monkeypatch.setattr(credit_lane, "read_routing_budget", _credit_balance_snapshot)
    assert admission_dispatch.dispatch(model=model, mode="read-only") == 2
    err = capsys.readouterr().err
    assert "❌ dispatch refused: CREDIT_PERIOD_MODEL_REFUSED: lane codex is credit_balance_present" in err
    assert f"model {model} is outside the credit-period allowlist [{CURRENT_SOL}, gpt-6-luna, gpt-6.3-astra]" in err
    assert "credit_lanes.yaml" in err
    assert not admission_dispatch.spawned
    assert not (admission_dispatch.box.repo / ".worktrees").exists()
    _assert_pre_start_refusal(_admission_refusal("adm-worker"), "headroom")


@pytest.mark.parametrize("model", ["gpt-6.3-astra", "codex:gpt-6-luna", CURRENT_SOL.upper(), None])
def test_admission_accepts_allowlisted_and_default_models_without_reading_state(monkeypatch, model):
    """Ported from tests/test_credit_lane.py::test_admission_accepts_allowlisted_and_default_models_without_reading_state."""
    from lu_machinery.dispatcher import host_admission as admission
    from lu_machinery.fleet import credit_lane

    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **_k: pytest.fail("must not read state"))
    assert admission.credit_period_refusal("codex", model) is None


@pytest.mark.parametrize(
    "model,effort,offered",
    [("gpt-6.2-astra", "xhigh", "high"), ("gpt-6.2-astra", "medium", "high"),
     (CURRENT_SOL, "max", "medium, high"), (CURRENT_SOL, "xhigh", "medium, high")],
)
def test_codex_effort_outside_model_efforts_refused(model, effort, offered):
    """Defect class: a model silently run at an effort the operator excluded (2026-11-17).

    The refusal names the catalog list and never maps the effort; offered efforts and an
    omitted effort (the adapter default) still pass admission.
    """
    from lu_machinery.dispatcher.checks import check_model_admission

    with pytest.raises(ValueError, match=rf"does not offer effort '{effort}'; offered: {offered} \(model catalog"):
        check_model_admission("codex", model, "read-only", {"effort": effort}, b"")
    for allowed in (*offered.split(", "), None):
        check_model_admission("codex", model, "read-only", {"effort": allowed}, b"")


def test_force_admission_records_the_reason(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_force_admission_records_the_reason."""
    from lu_machinery.dispatcher import host_admission as admission

    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    assert admission_dispatch.dispatch("--force-admission", "hotfix #1234 while one worker drains") == 0
    err = capsys.readouterr().err
    assert "overridden by --force-admission ('hotfix #1234 while one worker drains')" in err
    assert "effective cap 2, telemetry=unavailable:unreachable" in err
    decision = store.read("adm-worker")["admission"]
    assert decision["admitted"] is False
    assert decision["forced"] is True
    assert decision["force_reason"] == "hotfix #1234 while one worker drains"
    assert decision["max_live_write_workers"] == 0
    assert decision["meter"] == "codex:a"
    assert decision["meter_effective_cap"] == 2
    assert decision["meter_telemetry"] == "unavailable:unreachable"

    # F6: a forced override that first becomes necessary under the lock reports the override line.
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "2")
    monkeypatch.setenv("DISPATCH_MIN_METER_LAUNCH_INTERVAL_S", "0")
    real_evaluate = admission.evaluate
    eval_calls = []

    def evaluate_tight_on_lock(mode, **kwargs):
        eval_calls.append(kwargs)
        if len(eval_calls) == 2:
            store.replace(dict(schema_version=2, task_id="race-other", status="running", mode="workspace-write",
                               pid=os.getpid(), process_start=worker._identity(os.getpid())))
        return real_evaluate(mode, **kwargs)

    monkeypatch.setattr(admission, "evaluate", evaluate_tight_on_lock)
    assert admission_dispatch.dispatch("--force-admission", "locked host race", task_id="adm-locked-force") == 0
    locked_err = capsys.readouterr().err
    assert "admitted —" in locked_err
    assert "overridden by --force-admission ('locked host race')" in locked_err
    locked_rec = store.read("adm-locked-force")["admission"]
    assert locked_rec["forced"] is True and locked_rec["admitted"] is False


def test_force_admission_requires_a_reason(admission_dispatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_force_admission_requires_a_reason."""
    assert admission_dispatch.dispatch("--force-admission", "   ") == 2
    assert "--force-admission requires a non-empty reason" in capsys.readouterr().err
    assert not admission_dispatch.spawned


def test_live_forced_dispatch_on_a_full_disk_stops_at_the_first_gate(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_live_forced_dispatch_on_a_full_disk_stops_at_the_first_gate."""

    disk = _full_disk(monkeypatch, 90.0)
    assert admission_dispatch.dispatch("--force-admission", "hotfix while the disk drains") == 4
    # Disk admission measures, alerts and refuses; only each task's creator removes its worktree.
    assert disk["alerts"]
    assert "--force-admission cannot override a full disk" in capsys.readouterr().err
    assert not admission_dispatch.spawned
    _assert_pre_start_refusal(_admission_refusal("adm-worker"), "admission_capacity")
    _assert_capacity_diagnostic(_admission_refusal("adm-worker"), "disk_pressure", False)
    assert not (admission_dispatch.box.repo / ".worktrees").exists()


def test_locked_recheck_holds_a_disk_refusal_against_a_force_reason(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_locked_recheck_holds_a_disk_refusal_against_a_force_reason."""

    _full_disk(monkeypatch, 60.0, 90.0)
    monkeypatch.setattr(git, "create_worktree", lambda *_a, **_k: pytest.fail("must not create a worktree"))
    assert admission_dispatch.dispatch("--force-admission", "hotfix while the disk drains") == 4
    err = capsys.readouterr().err
    assert "disk 90.0% used" in err and "--force-admission cannot override a full disk" in err
    assert not admission_dispatch.spawned
    _assert_pre_start_refusal(_admission_refusal("adm-worker"), "admission_capacity")
    _assert_capacity_diagnostic(_admission_refusal("adm-worker"), "disk_pressure", False)


def test_force_admission_skips_the_early_refusal(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_force_admission_skips_the_early_refusal."""
    from lu_machinery.orchestration import dispatch_admission

    overloaded = dispatch_admission.HostProbe(mem_available_bytes=1024**3, load1=40.0, cpu_count=8, proc_available=True)
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: overloaded)
    # Without --force-admission, the early host-only precheck refuses and labels meter telemetry "not checked".
    assert admission_dispatch.dispatch(task_id="adm-early") == 3
    early_err = capsys.readouterr().err
    assert "meter telemetry=not checked, effective cap=none" in early_err
    early_refusal = _admission_refusal("adm-early")
    _assert_pre_start_refusal(early_refusal, "admission_capacity")
    _assert_capacity_diagnostic(early_refusal, "host_preflight", True)
    assert early_refusal["admission"]["meter_telemetry"] == "not checked"
    assert early_refusal["admission"]["meter_effective_cap"] is None

    assert admission_dispatch.dispatch("--force-admission", "drain one worker") == 0
    assert "overridden by --force-admission ('drain one worker'): MemAvailable 1.0 GiB" in capsys.readouterr().err
    assert store.read("adm-worker")["admission"]["forced"] is True


def test_early_refusal_reports_an_invalid_threshold_as_an_invalid_request(admission_dispatch, monkeypatch, capsys):
    """Ported from tests/test_delegate_admission.py::test_early_refusal_reports_an_invalid_threshold_as_an_invalid_request."""
    from lu_machinery.orchestration import dispatch_admission

    monkeypatch.setenv("DISPATCH_MIN_MEM_AVAILABLE_GIB", "-1")
    assert admission_dispatch.dispatch() == 2
    err = capsys.readouterr().err
    assert "invalid dispatch admission threshold: DISPATCH_MIN_MEM_AVAILABLE_GIB='-1' must be zero or more" in err
    assert "meter telemetry=not checked, effective cap=none" in err
    assert not admission_dispatch.spawned
    invalid_refusal = _admission_refusal("adm-worker")
    _assert_capacity_diagnostic(invalid_refusal, "admission_config", False)
    assert invalid_refusal["admission"]["meter_telemetry"] == "not checked"
    assert invalid_refusal["admission"]["meter_effective_cap"] is None
    assert invalid_refusal["admission"]["forced"] is False

    # F7: admission-lock timeout also emits and persists typed meter telemetry ("not checked").
    monkeypatch.delenv("DISPATCH_MIN_MEM_AVAILABLE_GIB")

    def busy_lock(*_a, **_k):
        raise dispatch_admission.AdmissionLockTimeout("lock held by test")

    monkeypatch.setattr(dispatch_admission, "admission_lock", busy_lock)
    assert admission_dispatch.dispatch(task_id="adm-lock-timeout") == 3
    lock_err = capsys.readouterr().err
    assert "dispatch admission lock unavailable" in lock_err
    assert "meter telemetry=not checked, effective cap=none" in lock_err
    lock_refusal = _admission_refusal("adm-lock-timeout")
    _assert_capacity_diagnostic(lock_refusal, "admission_lock", True)
    assert lock_refusal["admission"]["meter_telemetry"] == "not checked"
    assert lock_refusal["admission"]["meter_effective_cap"] is None
    assert lock_refusal["admission"]["forced"] is False


@pytest.mark.parametrize(("load1", "reason"), [(40.0, "above_limit"), (None, "unavailable")])
def test_read_only_admission_ignores_load_or_strands_review(admission_dispatch, monkeypatch, capsys, load1, reason):
    """A load deferral must leave the exact review request retryable, even at the locked recheck."""
    from lu_machinery.orchestration import dispatch_admission

    monkeypatch.setenv("DISPATCH_MAX_LOAD_PER_CPU", "1")
    healthy = dispatch_admission.HostProbe(mem_available_bytes=64 * 1024**3, load1=8.0, cpu_count=8, proc_available=True)
    blocked = dataclasses.replace(healthy, load1=load1)
    samples = iter([healthy, blocked] if load1 is not None else [blocked])
    monkeypatch.setattr(dispatch_admission, "probe_host", lambda: next(samples, healthy))
    flags = ("--require-review-verdict", *admission_dispatch.box.review_target("gpt-6.3-astra"))

    def review():
        return admission_dispatch.dispatch(*flags, model="gpt-6.3-astra", mode="read-only")

    assert review() == 3
    message = capsys.readouterr().err
    deferral = message.splitlines()[-1]
    assert "dispatch admission deferred for a read-only worker" in deferral and "Retry" in deferral
    assert "MemAvailable" not in deferral
    assert not admission_dispatch.spawned and store.read("adm-worker", missing_ok=True) is None
    refusal = _admission_refusal("adm-worker")
    _assert_capacity_diagnostic(refusal, "host_capacity", True)
    assert refusal["admission"]["load_defer"] == reason
    assert review() == 0
    [started] = admission_dispatch.spawned
    assert started["require_review_verdict"] and started["worktree_base_sha"] == flags[-1]
    assert started["admission"]["load_per_cpu"] == 1


@pytest.mark.parametrize("failure", ["prompt-collision", "log-directory", "interrupted-setup"])
def test_spawn_setup_failure_never_strands_published_record(tmp_path, monkeypatch, failure):
    """Setup can fail after record publication but before any supervisor exists."""
    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, "setup-failure")
    path.parent.mkdir()
    if failure == "prompt-collision":
        spec.prompt_file.write_bytes(b"original prompt")
        expected = FileExistsError
    elif failure == "log-directory":
        (path.parent / "logs").touch()
        expected = FileExistsError
    else:
        create = store.create

        def interrupted(*args):
            create(*args)
            raise KeyboardInterrupt

        monkeypatch.setattr(store, "create", interrupted)
        expected = KeyboardInterrupt
    with pytest.raises(expected):
        worker.start(spec, record, b"submitted prompt", 60)
    state = store.read(spec.task_id)
    _assert_pre_start_refusal(state, "setup_refusal")
    assert state["returncode_reason"] == "spawn_setup_failed"
    assert state["pid"] is None
    assert state["finished_at"]
    assert "admission_hold" not in state
    if failure == "prompt-collision":
        assert spec.prompt_file.read_bytes() == b"original prompt"


def test_launch_error_survives_a_cleanup_failure(tmp_path, monkeypatch, caplog):
    """Defect class: an error raised while recording a failed launch replaced the launch error."""
    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, "cleanup-masks-launch")
    path.parent.mkdir(parents=True)
    (path.parent / "logs").touch()
    real = store.replace
    calls = {"n": 0}

    def flaky(record, path=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("injected launch cleanup failure")
        return real(record, path, **kwargs)

    monkeypatch.setattr(store, "replace", flaky)
    with caplog.at_level(logging.WARNING, logger="lu_machinery.dispatcher.worker"), pytest.raises(FileExistsError):
        worker.start(spec, record, b"submitted prompt", 60)
    state = store.read(spec.task_id)
    assert calls["n"] == 2
    assert state["status"] == "failed"
    assert state["returncode_reason"] == "spawn_setup_failed"
    assert state["error"] == "spawn_setup_failed: FileExistsError"
    assert state["pid"] is None
    assert "admission_hold" not in state
    assert state["launch_cleanup_error"] == "OSError: injected launch cleanup failure"
    assert "launch cleanup failed" in caplog.text
    assert "OSError: injected launch cleanup failure" in caplog.text


def test_spawn_setup_failure_does_not_overwrite_existing_run(tmp_path, monkeypatch):
    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, "duplicate-run")
    other = {**record, "run_nonce": "other-run"}
    store.create(other, b"original")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="task id already exists"):
        worker.start(spec, record, b"duplicate", 60)
    assert path.read_bytes() == before


@pytest.mark.parametrize("command", ["list", "status", "wait", "list-active"])
def test_cli_recovers_old_spawn_without_process(sandbox, command):
    """Existing ownerless records settle through the actual dispatcher entry point."""
    sandbox.tasks.mkdir(exist_ok=True)
    path = sandbox.tasks / "old-spawn.json"
    path.write_text(json.dumps(dict(schema_version=2, task_id="old-spawn", run_nonce="old-nonce",
                                   status="spawning", pid=None, started_at="2026-01-01T00:00:00Z")))
    args = {"list": ["list", "--full"], "status": ["status", "old-spawn"],
            "wait": ["wait", "old-spawn", "--run-nonce", "old-nonce", "--timeout", "0.1"],
            "list-active": ["list", "--status", "spawning"]}[command]
    response = json.loads(sandbox.cli(*args, expected=1 if command == "wait" else 0).stdout)
    if command == "list-active":
        assert response == []
    else:
        state = response[0] if command == "list" else response
        assert state["status"] == "crashed"
        assert state["returncode_reason"] == "spawn_process_missing"
        assert state["finished_at"]
    saved = json.loads(path.read_text())
    assert saved["status"] == "crashed"
    assert saved["run_nonce"] == "old-nonce"


@pytest.mark.parametrize("case", ["recent", "live-owner", "unknown-owner", "pid", "terminal", "legacy"])
def test_stale_spawn_recovery_preserves_unproven_or_live_records(tmp_path, monkeypatch, case):
    from lu_machinery.orchestration.dispatch_admission import new_admission_hold

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    record = dict(schema_version=2, task_id="preserved", run_nonce="same-run", status="spawning",
                  pid=None, started_at="2026-01-01T00:00:00Z")
    if case == "recent":
        record["started_at"] = store.now()
    elif case == "live-owner":
        record["admission_hold"] = new_admission_hold("same-run")
    elif case == "unknown-owner":
        record["admission_hold"] = {"run_nonce": "same-run", "owner_pid": os.getpid(), "owner_identity": "unverifiable"}
    elif case == "pid":
        record.update(pid=os.getpid(), process_start=worker._identity(os.getpid()))
    elif case == "terminal":
        record["status"] = "failed"
    else:
        record.pop("schema_version")
    store.replace(record)
    before = store.record_path("preserved").read_bytes()
    assert worker._observe(record)["status"] == record["status"]
    assert store.record_path("preserved").read_bytes() == before


def test_stale_spawn_recovery_rechecks_process_before_terminalizing(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    stale = dict(schema_version=2, task_id="racing-spawn", run_nonce="same-run", status="spawning",
                 pid=None, started_at="2026-01-01T00:00:00Z")
    current = {**stale, "status": "running", "pid": os.getpid(),
               "process_start": worker._identity(os.getpid())}
    store.replace(current)
    assert worker._observe(stale)["status"] == "running"
    assert store.read("racing-spawn")["status"] == "running"


@pytest.mark.parametrize("command", ["status", "wait"])
def test_foreign_pid_namespace_observer_never_crashes_invisible_live_supervisor(tmp_path, monkeypatch, capsys,
                                                                                command):
    """Defect class: a record rewritten to crashed because its supervisor is invisible from another PID namespace.

    In an AGY sandbox (bwrap --unshare-pid, its own /proc) the host supervisor's /proc entry is absent, so its
    identity reads as gone although it still runs (#2502). Status and wait must leave the record untouched and
    report liveness unknown, once per run.
    """
    from lu_machinery.orchestration import dead_worker_state

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    record = dict(schema_version=2, task_id="nested-observer", run_nonce="live-run", status="running",
                  agent="agy", mode="workspace-write", pid=os.getpid(),
                  process_start=worker._identity(os.getpid()), started_at=store.now())
    store.replace(record)
    path = store.record_path("nested-observer")
    before = path.read_bytes()
    nested = "pid:[4026532999]"  # any namespace but the initial one
    monkeypatch.setattr(dead_worker_state, "_pid_namespace", lambda process="self": nested)
    monkeypatch.setattr(dead_worker_state, "_proc_pid_namespace", lambda: nested)
    monkeypatch.setattr(worker, "_identity", lambda _pid: None)  # /proc/<host pid> is absent in the nested view
    # Settlement side effects need a real worktree; stub them so a wrongful settlement shows as a crashed write.
    monkeypatch.setattr(worker, "_spec", lambda *_args: None)
    monkeypatch.setattr(worker.git, "snapshot_delivery", lambda *_args: {})
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    worker._LIVENESS_UNKNOWN.discard(("nested-observer", "live-run"))
    if command == "status":
        observed, code = worker._observe(store.read("nested-observer", "live-run")), 0
    else:
        observed, code = worker.wait("nested-observer", "live-run", timeout=0.2, poll_interval=0.01)
    assert observed["status"] == "running"
    assert code == (0 if command == "status" else 124)
    assert path.read_bytes() == before
    assert capsys.readouterr().err.count("supervisor liveness unknown") == 1


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_dispatch_prompt_destination_collision_settles_failed_spawn(sandbox, mode):
    """A prompt file that already holds the submission is that task's prompt, not a failed spawn.

    A different occupant still fails closed
    (``test_spawn_setup_failure_never_strands_published_record``).
    """
    sandbox.tasks.mkdir(exist_ok=True)
    prompt = sandbox.tasks / "prompt-collision.prompt"
    prompt.write_text("the operator's submitted prompt")
    sandbox.cli("dispatch", "--agent", "sol", "--model", "echo", "--task-id", "prompt-collision",
                "--mode", mode, "--prompt-file", str(prompt))
    state = json.loads(sandbox.cli("status", "prompt-collision").stdout)
    assert state["status"] in {"spawning", "running", "done"}
    assert state.get("returncode_reason") != "spawn_setup_failed"
    assert state.get("pid")
    assert prompt.read_text() == "the operator's submitted prompt"


def _write_rate_limits(usage_dir, agent, model, account):
    from datetime import UTC, datetime

    from lu_machinery.agent_runtime import usage

    usage._reset_rate_limit_cache_for_tests()
    for path in usage_dir.glob("usage_*.jsonl"):
        path.unlink()
    stamp = datetime.now(UTC).isoformat()
    rows = []
    for _ in range(2):
        row = {"ts": stamp, "agent": agent, "model": model, "outcome": "rate_limited"}
        if account is not None:
            row["codex_account"] = account
        rows.append(row)
    (usage_dir / f"usage_{agent}-fixture.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_runtime_headroom_gates_each_codex_account_on_its_own_events(tmp_path, monkeypatch):
    """Account a's rate-limit events stopped a b-sub task (#12735).

    The supervisor asked for runtime headroom without the record's Codex account.
    """
    from lu_machinery.agent_runtime import usage
    from lu_machinery.agent_runtime.errors import RateLimitedError
    from lu_machinery.dispatcher import git, headroom

    usage_dir = tmp_path / "usage"
    tasks = tmp_path / "tasks"
    usage_dir.mkdir()
    tasks.mkdir()
    (tasks / "logs").mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("LU_BYPASS_RATE_LIMIT", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)  # this process is account a ("sub")
    monkeypatch.setattr(usage, "_usage_dir", lambda: usage_dir)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_args, **_kwargs: {})
    usage._reset_rate_limit_cache_for_tests()
    model = CURRENT_SOL
    real = headroom.check_runtime
    seen = {}

    def spy(agent, model_name, *, codex_account=None, agy_account=None):
        seen["codex_account"] = codex_account
        try:
            real(agent, model_name, codex_account=codex_account, agy_account=agy_account)
        except RateLimitedError:
            seen["admitted"] = False
            raise
        seen["admitted"] = True
        # The real check admitted the task. Stop here so the supervisor never launches a provider.
        raise RateLimitedError(agent, model_name, "headroom-admitted")

    monkeypatch.setattr(worker.headroom, "check_runtime", spy)

    def settle(task_id, agent, codex_account):
        prompt = tmp_path / f"{task_id}.prompt"
        prompt.write_bytes(b"prompt")
        spec = TaskSpec(task_id, agent, model if agent == "codex" else "claude-opus-5-6", None, "read-only",
                        tmp_path, prompt, tasks / f"{task_id}.result", codex_account=codex_account)
        record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
                                  {"research_owned_path": []})
        record["prompt_file"] = str(tasks / f"{task_id}.prompt")
        path = store.create(record, b"prompt")
        worker.supervise(path, {}, 10)
        return json.loads(path.read_text())

    _write_rate_limits(usage_dir, "codex", model, "sub")
    spared = settle("b-spared", "codex", "b-sub")
    assert seen == {"codex_account": "b-sub", "admitted": True}
    assert spared["status"] == "rate_limited"
    assert spared["error"] == f"codex/{CURRENT_SOL} rate limited: headroom-admitted"
    assert spared["provider_pgid"] is None
    blocked_a = settle("a-blocked", "codex", "sub")
    assert seen == {"codex_account": "sub", "admitted": False}
    assert blocked_a["status"] == "rate_limited"
    assert "headroom-admitted" not in blocked_a["error"]
    assert "rate_limited" in blocked_a["error"]

    _write_rate_limits(usage_dir, "codex", model, "b-sub")
    blocked_b = settle("b-blocked", "codex", "b-sub")
    assert seen == {"codex_account": "b-sub", "admitted": False}
    assert blocked_b["status"] == "rate_limited"
    assert "headroom-admitted" not in blocked_b["error"]

    _write_rate_limits(usage_dir, "claude", "claude-opus-5-6", None)
    claude_blocked = settle("claude-own", "claude", None)
    assert seen == {"codex_account": None, "admitted": False}
    assert claude_blocked["error"].startswith("claude/claude-opus-5-6 rate limited:")
    _write_rate_limits(usage_dir, "codex", model, "sub")
    claude_clear = settle("claude-clear", "claude", None)
    assert seen == {"codex_account": None, "admitted": True}
    assert claude_clear["error"] == "claude/claude-opus-5-6 rate limited: headroom-admitted"
    usage._reset_rate_limit_cache_for_tests()



_SAFE_MODE = {"set_at": "2026-11-18T18:00:00Z", "reason": "two fast deaths", "generation": 3, "outage_id": "out-7"}


def _cto_seat(monkeypatch, tmp_path, body, *, seat=True):
    """This process is the CTO seat (or a plain shell); the safe-mode file holds ``body`` (``None``: absent)."""
    from lu_machinery import config

    path = tmp_path / "cto-seat" / "safe-mode.json"
    monkeypatch.setattr(config, "CTO_SAFE_MODE_FILE", str(path))
    for name in ("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC"):
        monkeypatch.delenv(name, raising=False)
    if seat:
        monkeypatch.setenv("SESSION_SEAT", "cto")
    if body is not None:
        path.parent.mkdir()
        if callable(body):
            body(path)
        else:
            path.write_text(body if isinstance(body, str) else json.dumps(body))
    return path


def test_cto_safe_mode_refuses_a_cto_write_dispatch(admission_dispatch, tmp_path, monkeypatch, capsys):
    """Defect class: a CTO seat in safe mode starts new write work."""
    path = _cto_seat(monkeypatch, tmp_path, _SAFE_MODE)
    assert admission_dispatch.dispatch() == 2
    err = capsys.readouterr().err
    assert "CTO_SAFE_MODE: write dispatch refused" in err
    assert str(path) in err and "two fast deaths" in err and "out-7" in err
    assert not admission_dispatch.spawned
    _assert_pre_start_refusal(_admission_refusal("adm-worker"), "route_eligibility")


@pytest.mark.parametrize("directory_mode", [None, 0o300], ids=["no-directory", "cleared-traverse-only-directory"])
def test_cto_write_dispatch_runs_without_a_safe_mode_file(admission_dispatch, tmp_path, monkeypatch, capsys,
                                                         directory_mode):
    """Defect class: the safe-mode check refuses a CTO seat that is not in safe mode, or once the file is cleared."""
    path = _cto_seat(monkeypatch, tmp_path, None)
    if directory_mode is not None:
        path.parent.mkdir()
        path.parent.chmod(directory_mode)
    try:
        assert admission_dispatch.dispatch() == 0
    finally:
        if directory_mode is not None:
            path.parent.chmod(0o700)
    assert "CTO_SAFE_MODE" not in capsys.readouterr().err
    assert [record["task_id"] for record in admission_dispatch.spawned] == ["adm-worker"]


@pytest.mark.parametrize("body", [
    "{not json", json.dumps({**_SAFE_MODE, "generation": "3"}), "[]",
    json.dumps({**_SAFE_MODE, "reason": "x" * 70_000}),
    lambda path: path.symlink_to(path.with_name("missing-target")),
    lambda path: os.mkfifo(path),
    lambda path: path.mkdir(),
], ids=["syntax", "field-type", "not-object", "oversized", "dangling-symlink", "fifo-without-writer", "directory"])
def test_malformed_cto_safe_mode_file_refuses_fail_closed(admission_dispatch, tmp_path, monkeypatch, capsys, body):
    """Defect class: an unreadable safe-mode file is treated as no safe mode (fail open)."""
    _cto_seat(monkeypatch, tmp_path, body)
    assert admission_dispatch.dispatch() == 2
    assert "CTO_SAFE_MODE_UNREADABLE: write dispatch refused" in capsys.readouterr().err
    assert not admission_dispatch.spawned


@pytest.mark.parametrize("mode,flags", [("read-only", ()), ("workspace-write", ("--print-advisory-binding",))],
                         ids=["read-only", "advisory-binding"])
def test_cto_safe_mode_keeps_read_only_dispatch(admission_dispatch, tmp_path, monkeypatch, capsys, mode, flags):
    """Defect class: safe mode blocks the read-only diagnosis the CTO needs, or the advisory binding it computes."""
    _cto_seat(monkeypatch, tmp_path, _SAFE_MODE)
    assert admission_dispatch.dispatch(*flags, mode=mode) == 0
    captured = capsys.readouterr()
    assert "CTO_SAFE_MODE" not in captured.err
    assert bool(flags) is (len(captured.out.strip()) == 64)


@pytest.mark.parametrize("flags", [(), ("--initiator", "claude-cto")], ids=["plain", "copied-cto-initiator"])
def test_cto_safe_mode_leaves_a_dispatched_worker_alone(admission_dispatch, tmp_path, monkeypatch, capsys, flags):
    """Defect class: safe mode stops a running worker's own chain, even one that copies the CTO's initiator."""
    _cto_seat(monkeypatch, tmp_path, _SAFE_MODE)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-parent")
    assert admission_dispatch.dispatch(*flags) == 0
    assert "CTO_SAFE_MODE" not in capsys.readouterr().err
    assert admission_dispatch.spawned[0]["parent_task_id"] == "worker-parent"


@pytest.mark.parametrize("initiator", ["claude-cto", "claude-cto-27b21508"])
def test_cto_safe_mode_refuses_the_cto_initiator_option(admission_dispatch, tmp_path, monkeypatch, capsys, initiator):
    """Defect class: a write dispatch naming the CTO seat as initiator escapes safe mode outside its session."""
    _cto_seat(monkeypatch, tmp_path, _SAFE_MODE, seat=False)
    assert admission_dispatch.dispatch("--initiator", initiator) == 2
    assert "CTO_SAFE_MODE: write dispatch refused" in capsys.readouterr().err
    assert not admission_dispatch.spawned


def test_provider_setup_refusal_records_typed_code_and_falls_back_safely(tmp_path, monkeypatch):
    """Defect class: provider setup exceptions drop their typed .code (e.g. NodeToolchainError) or leak unsafe values."""
    from enum import StrEnum

    from lu_machinery.dispatcher import site_deps

    class _TypedValueError(ValueError):
        def __init__(self, message, code):
            super().__init__(message)
            self.code = code

    class _TypedOSError(OSError):
        def __init__(self, message, code):
            super().__init__(message)
            self.code = code

    class _CodeEnum(StrEnum):
        PIN = "node_pin_conflict"

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "logs").mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_k: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a, **_k: {})

    def run_supervise(task_id, worktree):
        prompt = tmp_path / f"{task_id}.prompt"
        prompt.write_bytes(b"prompt")
        spec = TaskSpec(task_id, "codex", CURRENT_SOL, None, "read-only", worktree, prompt, tasks / f"{task_id}.result")
        record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
                                  {"research_owned_path": []})
        record["prompt_file"] = str(tasks / f"{task_id}.prompt")
        path = store.create(record, b"prompt")
        worker.supervise(path, {}, 10)
        return json.loads(path.read_text())

    # Real NodeToolchainError path: worktree pins an unavailable Node version through _provider_env -> child_env.
    real_tree = tmp_path / "real-tree"
    real_tree.mkdir()
    (real_tree / ".nvmrc").write_text("99.0.0\n", encoding="utf-8")
    empty_roots = tmp_path / "empty-node-roots"
    empty_roots.mkdir()
    monkeypatch.setenv(site_deps.NODE_TOOLCHAIN_DIRS_ENV, str(empty_roots))
    monkeypatch.setenv("PATH", str(empty_roots))
    monkeypatch.setattr(site_deps, "DEFAULT_NODE_TOOLCHAIN_DIRS", ())
    real_settled = run_supervise("real-node-unavailable", real_tree)
    _assert_pre_start_refusal(real_settled, "setup_refusal")
    assert real_settled["error"] == "provider_setup_refused: node_toolchain_unavailable (NodeToolchainError)"

    # Runtime-context setup exceptions: typed codes stay visible; missing, non-string, or unsafe codes fall back.
    cases = [
        ("node-pin", site_deps.NodeToolchainError("bad /secret/path", code="node_pin_invalid"),
         "provider_setup_refused: node_pin_invalid (NodeToolchainError)"),
        ("typed-val", _TypedValueError("secret detail", "custom_setup_refusal"),
         "provider_setup_refused: custom_setup_refusal (_TypedValueError)"),
        ("enum-code", _TypedValueError("detail", _CodeEnum.PIN),
         "provider_setup_refused: node_pin_conflict (_TypedValueError)"),
        ("typed-os", _TypedOSError("detail", "os_setup.v1-denied"),
         "provider_setup_refused: os_setup.v1-denied (_TypedOSError)"),
        ("plain-val", ValueError("contains /home/secret"),
         "provider_setup_refused: ValueError"),
        ("plain-os", FileNotFoundError(2, "missing", "/etc/secret"),
         "provider_setup_refused: FileNotFoundError"),
        ("int-code", _TypedOSError("http-like", 404),
         "provider_setup_refused: _TypedOSError"),
        ("none-code", _TypedValueError("none", None),
         "provider_setup_refused: _TypedValueError"),
        ("empty-code", _TypedValueError("empty", ""),
         "provider_setup_refused: _TypedValueError"),
        ("space-code", _TypedValueError("spaces", "bad code /secret"),
         "provider_setup_refused: _TypedValueError"),
        ("newline-code", _TypedValueError("newline", "node_pin_invalid\n"),
         "provider_setup_refused: _TypedValueError"),
        ("traversal-code", _TypedValueError("dots", "a..b"),
         "provider_setup_refused: _TypedValueError"),
        ("colon-code", _TypedValueError("colon", "a:b"),
         "provider_setup_refused: _TypedValueError"),
        ("bidi-code", _TypedValueError("bidi", "ok\u202ecode"),
         "provider_setup_refused: _TypedValueError"),
        ("long-code", _TypedValueError("long", "a" * 65),
         "provider_setup_refused: _TypedValueError"),
    ]
    for task_id, exc, expected_error in cases:
        monkeypatch.setattr(worker.runtime_context, "build", lambda *_a, _exc=exc, **_k: (_ for _ in ()).throw(_exc))
        settled = run_supervise(task_id, tmp_path)
        _assert_pre_start_refusal(settled, "setup_refusal")
        assert settled["error"] == expected_error, task_id

    # Outer pre-launch OSError path (child is None when Popen fails with a typed OSError).
    monkeypatch.setattr(
        worker.runtime_context, "build",
        lambda spec, env: Invocation([sys.executable, "-c", "pass"], b"", env, None),
    )
    monkeypatch.setattr(worker, "_in_boundary", lambda _spec: False)
    monkeypatch.setattr(worker, "create_dispatch_lease", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_discard_read_only_scratch", lambda *_a, **_k: None)
    monkeypatch.setattr(
        worker.subprocess, "Popen",
        lambda *_a, **_k: (_ for _ in ()).throw(_TypedOSError("exec refused", "exec_policy_refused")),
    )
    prelaunch = run_supervise("prelaunch-typed-os", tmp_path)
    _assert_pre_start_refusal(prelaunch, "setup_refusal")
    assert prelaunch["error"] == "provider_setup_refused: exec_policy_refused (_TypedOSError)"


def test_retired_native_claude_alias_is_refused_in_model_admission(monkeypatch):
    """Defect class: native Claude alias bypasses retired_model_refusal in dispatcher checks.check_model_admission."""
    from copy import deepcopy

    from lu_machinery.dispatcher import checks
    from lu_machinery.dispatcher.providers import claude as claude_provider
    from lu_machinery.review import model_catalog

    assert claude_provider.model_id(" sonnet [1m] ") == "claude-sonnet-5-6"
    assert claude_provider.model_id(" haiku [1m] ") == "claude-haiku-5-5"

    # A family whose newest model is retired: its alias is refused, too.
    retired = deepcopy(model_catalog.load_model_catalog())
    del retired["models"]["claude-sonnet-5-6"]
    with monkeypatch.context() as patched:
        for module in (model_catalog, checks):
            patched.setattr(module, "load_model_catalog", lambda *_a, **_k: retired)
        for alias in ("sonnet", "sonnet[1m]", "SONNET", " sonnet [1m] "):
            with pytest.raises(ValueError, match="retired in the model catalog"):
                checks.check_model_admission("claude", alias, "read-only", {}, b"")
    # Control: an active native Claude alias remains admitted.
    checks.check_model_admission("claude", "opus", "read-only", {}, b"")

    # Also verify the red_team_only branch normalizes native aliases before retired_model_refusal.
    rt_catalog = deepcopy(model_catalog.load_model_catalog())
    rt_catalog["models"]["claude-opus-5-6"]["red_team_only"] = {
        "expires_at": "2099-01-01T00:00:00Z",
        "review_mode": "red_team",
        "review_profile": "code",
        "transport": "native_claude",
        "author_model": "gpt-6.2-sol",
        "role": "red_team_review",
    }
    monkeypatch.setattr(checks, "load_model_catalog", lambda: rt_catalog)
    with pytest.raises(ValueError, match="restricted to red-team code review"):
        checks.check_model_admission("claude", "opus[1m]", "read-only", {}, b"")


def test_dispatcher_agy_admission_refuses_sonnet_while_admitting_opus_and_hydrogen():
    """Defect class: dispatcher AGY admission admits retired Sonnet while Opus and Hydrogen stay routable."""
    from lu_machinery.dispatcher import checks

    for retired_model in ("claude-sonnet-5-5", "claude-sonnet-5-5-high"):
        with pytest.raises(ValueError, match="is retired in the model catalog"):
            checks.check_model_admission("agy", retired_model, "workspace-write", {}, b"")

    # Controls: active AGY Opus and retained Hydrogen pins remain admitted.
    for active_model in ("claude-opus-5-5", "claude-opus-5-5-high", "gemini-4-hydrogen-medium"):
        checks.check_model_admission("agy", active_model, "workspace-write", {}, b"")


pytestmark = pytest.mark.usefixtures("sources_product_root")


@pytest.mark.parametrize(("changes", "reason"), [
    ({"agent": "claude"}, "provider"),
    ({"agent": "sol"}, "provider"),
    ({"model": CURRENT_SOL}, "provider"),
    ({"provider": "openrouter"}, "provider"),
    ({"mode": "read-only"}, "mode"),
    ({"mode": "orchestrator"}, "mode"),
    ({"stream": "epic:1"}, "mode"),
    ({"review-profile": "code"}, "review"),
    ({"review-mode": "cross_family"}, "review"),
    ({"review-id": "r", "attempt-id": "a", "review-attempt": "manifest"}, "review"),
    ({"mode": "read-only", "require-review-verdict": True}, "review"),
    ({"risk": "critical"}, "review"),
    ({"subject-family": "google"}, "review"),
    ({"advisory-role": "bounded_advisory_envelope"}, "advisory"),
    ({"advisory-task": "advice"}, "advisory"),
    ({"advisory-binding": "sealed"}, "advisory"),
    ({"research-role": None}, "classification"),
    ({"research-role": "other"}, "classification"),
    ({"research-role": "driver"}, "classification"),
    ({"research-task-family": None}, "classification"),
    ({"research-task-family": "unknown"}, "classification"),
    ({"data-class": "public-docs"}, "classification"),
    ({"language-lane": "ukrainian"}, "language"),
    ({"review-profile": " Ukrainian "}, "language"),
    ({"research-track": "L2-UK-A1"}, "language"),
    ({"research-track": "unknown"}, "classification"),
    ({"owned-path": "src/data/daily/code.js"}, "content"),
    ({"research-task-family": "ukrainian-authoring"}, "language"),
    ({"research-task-family": "ukrainian-review"}, "language"),
    ({"owned-path": None}, "scope"),
    ({"owned-path": "src/*.py"}, "scope"),
    ({"owned-path": "src/[ab].py"}, "scope"),
    ({"owned-path": "src/../other.py"}, "scope"),
    ({"owned-path": "src"}, "scope"),
    ({"owned-path": "docs/guide.md"}, "scope"),
    ({"research-owned-path": "other.py"}, "scope"),
    ({"owned-path": "curriculum/lesson.py"}, "content"),
    ({"owned-path": "wiki/index.py"}, "content"),
    ({"owned-path": "src/content/docs/code.ts"}, "content"),
    ({"owned-path": "site/src/data/text.ts"}, "content"),
    ({"owned-path": "scripts/verification/stress_fix.py"}, "content"),
    ({"owned-path": "scripts/dispatcher/new.py"}, "security"),
    ({"owned-path": "lu_machinery/hooks/example.py"}, "security"),
    ({"research-owned-path": ".github/workflows/test.yml"}, "security"),
])
def test_short_rules_refusal_is_attributed_before_any_launch(tmp_path, monkeypatch, capsys, changes, reason):
    """Unknown and conflicting task metadata must not become short-rule provider requests."""
    from lu_machinery.dispatcher import cli

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.delenv(worker.ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.setattr(worker, "start", lambda *_a, **_kw: pytest.fail("worker started"))
    monkeypatch.setattr(providers, "load", lambda *_a: pytest.fail("provider loaded"))
    flags = {"task-id": "short-refused", "agent": "codex", "model": "gpt-6.3-astra", "mode": "workspace-write",
             "rules": "short", "research-role": "author", "research-task-family": "code", "owned-path": "src/x.py",
             "prompt": "Full-send. Write code.", **changes}
    argv = ["dispatch"]
    for key, value in flags.items():
        if value is not None:
            argv.append(f"--{key}")
            if value is not True:
                argv.append(value)
    refusal = []
    assert cli.main(argv, refusal_out=refusal) == 2
    code = "short_rules_" + reason
    assert code in capsys.readouterr().err
    assert [item.code for item in refusal] == [code]
    record = _admission_refusal("short-refused")
    _assert_pre_start_refusal(record, "boundary_refusal")
    assert record["refusal_reason"] == code and record["requested_rules"] == "short"
    assert record["model"] == flags["model"] and record["run_nonce"]


@pytest.mark.parametrize("activated", [False, True], ids=["legacy", "changed-candidate"])
def test_stock_canary_cannot_enable_slot_growth_while_old_callers_can_start(admission_dispatch, tmp_path, monkeypatch, activated):
    """The pre-tag hold excludes dispatches but an already-running governor can take more slots."""
    import time
    from datetime import UTC, datetime, timedelta

    from lu_machinery.common import admission_memory, test_slots
    from lu_machinery.dispatcher import cli
    from lu_machinery.orchestration import dispatch_admission as adm
    from lu_machinery.review import contract_canary
    from tests.dispatcher.conftest import run_git

    box = admission_dispatch.box
    pool = tmp_path / "slots"
    monkeypatch.setenv(test_slots.DIR_ENV, str(pool))
    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.COUNT_ENV, "8")
    monkeypatch.delenv(test_slots.HOLDER_ENV, raising=False)
    directory = _fake_pool(tmp_path / "slice", current=2**30, file_cache=0, high=64 * 2**30)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(adm.ENV_TEST_SLOT_MEM_GIB, "0.5")
    if activated:
        from pathlib import Path

        from lu_machinery.dispatcher import host_admission
        from lu_machinery.orchestration import release_pause
        from tests.common.test_test_slots import _proof_path

        proof = _proof_path(tmp_path, monkeypatch)
        installed = tmp_path / "installed"
        root = Path(admission_memory.__file__).resolve().parents[1]
        for relative in ("common/admission_memory.py", "common/test_slots.py",
                         "dispatcher/host_admission.py", "orchestration/dispatch_admission.py"):
            (installed / relative).parent.mkdir(parents=True, exist_ok=True)
            (installed / relative).write_bytes((root / relative).read_bytes() + b"\n")
        with monkeypatch.context() as prior:
            prior.setattr(admission_memory, "__file__", str(installed / "common/admission_memory.py"))
            prior.setattr(release_pause, "inspect_active_pauses", lambda root: [{"pause_id": "release"}])
            with host_admission.test_slot_transition() as challenge:
                proof.write_bytes(challenge)
                proof.chmod(0o444)
            assert admission_memory.current(pool, directory, 8) is not None
        inode = (pool / admission_memory.NAME).stat().st_ino
    started = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    for i in range(3):
        task_id = f"warm{i}"
        _fake_pool(directory / "lu-dispatch.slice" / f"{task_id}.scope", current=2**27, file_cache=0)
        store.replace(dict(schema_version=2, task_id=task_id, run_nonce=f"nonce-{i}", agent="codex",
                           mode="workspace-write", status="running", pid=os.getpid(), process_start=worker._identity(os.getpid()),
                           launch_mode="scope", launch_unit=task_id, started_at=started, provider_started_at=started))
    head = run_git(box.repo, "rev-parse", "HEAD")
    nonce = "a" * 32
    deadline = time.time() + 120
    adm.write_release_hold(box.tasks, nonce=nonce, head=head, expires_at=deadline, window_s=120)
    _, [(_, unit)], _ = contract_canary._run_steps(
        tmp_path / "canary", box.repo, "public", "example/public", head, sys.executable,
        {"codex": (CURRENT_SOL, {})}, 900, {}, "", nonce, deadline,
    )
    assert f"--setenv={adm.ENV_RELEASE_HOLD_NONCE}={nonce}" in unit
    monkeypatch.setenv(adm.ENV_RELEASE_HOLD_NONCE, nonce)
    args = unit[unit.index("dispatch"):]
    task = args[args.index("--task-id") + 1]
    # The earlier governor has no memory check. Its caller can still acquire below the hold.
    with test_slots.acquire(1, kind="pytest", wait_s=0, task_id="survivor"):
        code, _ = contract_canary.dispatch_when_admitted(
            cli.main, args, deadline, task_exists=lambda key: store.read(key, missing_ok=True) is not None,
            sleep=lambda _: pytest.fail("unexpected admission retry"),
        )
        assert code == 0
        record = store.read(task)
        assert record["mode"] == "read-only" and record["admission"]["admitted"]
        limits = adm.load_thresholds()
        measured_pending_gib = 3 * (limits.worker_mem_decay_floor_gib - 2**27 / 2**30)
        expected_bounded_burst_gib = round(max(0.0, limits.pool_burst_margin_gib - measured_pending_gib), 2)
        assert record["admission"]["pool_pending_gib"] == limits.pool_burst_margin_gib
        assert record["admission"]["pool_burst_gib"] == expected_bounded_burst_gib
        # Under a wide burst margin, the legacy no-census path still prices all eight slots (4 GiB)
        # even with only one locked, confirming the stock canary did not enable lock-census growth.
        wide = adm.evaluate(
            "read-only",
            box.tasks,
            thresholds=dataclasses.replace(limits, pool_burst_margin_gib=16.0),
            agent="codex",
            disk_guard=False,
            record_shadow=False,
        )
        assert wide.admitted and wide.to_record()["pool_burst_gib"] == 4
        assert not admission_memory.published(pool)
        if activated:
            assert (pool / admission_memory.NAME).stat().st_ino == inode


@pytest.mark.parametrize("mode", ["read-only", "workspace-write", "danger", "orchestrator"])
def test_managed_host_refuses_uncapped_popen_fallback_with_worker_memory_cap_unverified(
    tmp_path, monkeypatch, mode
):
    """Defect class: scope probe failure on a managed host falls back to uncapped Popen instead of refusing."""
    from lu_machinery import host_context
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    # Verify managed-host detection flips true when the default host binding exists.
    assert admission.is_managed_host() is False
    binding = tmp_path / "etc" / "host.v1.json"
    binding.parent.mkdir(parents=True)
    binding.write_text("{}", encoding="utf-8")
    with monkeypatch.context() as ctx:
        ctx.setattr(host_context, "DEFAULT_PATH", binding)
        assert admission.is_managed_host() is True

    monkeypatch.setattr(admission, "is_managed_host", lambda: True)
    monkeypatch.setattr(
        dispatch_isolation,
        "probe_isolation",
        lambda *_a, **_kw: dispatch_isolation.ProbeResult(ready=False, reason="user-manager: unavailable"),
    )
    popen = Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)

    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, f"managed-{mode}")
    spec = dataclasses.replace(spec, mode=mode)
    record["mode"] = mode

    with pytest.raises(admission.LaunchRefused) as exc_info:
        worker.start(spec, record, b"prompt", 60)

    assert exc_info.value.never_started is True
    popen.assert_not_called()
    state = json.loads(path.read_text())
    _assert_pre_start_refusal(state, "worker_placement")
    assert state["error"].startswith("worker_memory_cap_unverified: ")
    assert state["returncode_reason"] == "dispatch_isolation_failed"


@pytest.mark.parametrize("refusal_kind", ["isolation_probe", "invalid_cap_config"])
def test_managed_host_memory_cap_refusals_release_orchestrator_turn_lease(
    tmp_path, monkeypatch, refusal_kind
):
    """Defect class: managed-host pre-start memory cap refusals leak the orchestrator turn's stream lease (F1)."""
    from lu_machinery.dispatcher import admission, host_admission
    from lu_machinery.orchestration import dispatch_isolation

    monkeypatch.setattr(admission, "is_managed_host", lambda: True)
    if refusal_kind == "isolation_probe":
        monkeypatch.setattr(
            dispatch_isolation,
            "probe_isolation",
            lambda *_a, **_kw: dispatch_isolation.ProbeResult(ready=False, reason="user-manager: unavailable"),
        )
    else:
        monkeypatch.setenv("DISPATCH_WORKER_MEM_CAP_ORCHESTRATOR_GIB", "0")

    spec, record, path = _spawn_refused_record(tmp_path, monkeypatch, f"turn-cap-{refusal_kind}")
    stream = "epic:7"
    envelope = {"lease": {"holder": {"instance_id": record["run_nonce"], "task_id": record["task_id"]}}}
    record["schema_version"] = 2
    record["orchestrator"] = {"stream": stream}
    record["mode"] = "workspace-write"
    record["turn_lease"] = envelope
    progress: dict[str, bool] = {"record": False, "started": False, "refused_before_start": False}

    with pytest.raises(admission.LaunchRefused) as exc_info:
        worker.start(spec, record, b"prompt", 60, progress=progress)

    assert exc_info.value.never_started is True
    assert progress["refused_before_start"] is True
    state = json.loads(path.read_text())
    assert state["error"].startswith("worker_memory_cap_unverified: ")
    assert state["returncode_reason"] in host_admission._UNSTARTED_LAUNCH_REASONS
    assert host_admission._launch_failed_unstarted(
        record["task_id"], record["run_nonce"], stream, envelope,
    ) is True


def test_orchestrator_turn_uses_orchestrator_cap_and_unmanaged_scope_double_is_not_falsely_refused(
    tmp_path, monkeypatch
):
    """Defect class: orchestrator turns (record['orchestrator'] with mode='workspace-write') pick the write worker's cap, or unmanaged scope doubles fail readback."""
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    captured: dict[str, object] = {}

    def fake_spawn(*_a, **kw):
        captured["scope_limits"] = kw.get("scope_limits")
        raise admission.LaunchRefused(
            "stop-after-capture",
            {"status": "failed", "error": "dispatch_isolation_failed: stop"},
            never_started=True,
        )

    monkeypatch.setattr(admission, "spawn_supervisor", fake_spawn)
    monkeypatch.setenv(admission.ENV_WORKER_MEM_CAP_BY_MODE["orchestrator"], "7")  # the defaults are equal
    spec, record, _ = _spawn_refused_record(tmp_path, monkeypatch, "orch-cap-mode")
    record["orchestrator"] = {"stream": "machinery"}
    record["mode"] = "workspace-write"
    with pytest.raises(admission.LaunchRefused):
        worker.start(spec, record, b"prompt", 60)

    limits = captured["scope_limits"]
    assert isinstance(limits, dispatch_isolation.ScopeLimits)
    assert limits.memory is not None
    assert limits.memory.memory_max_bytes == admission.worker_memory_cap_bytes("orchestrator")
    assert limits.memory.memory_max_bytes < admission.worker_memory_cap_bytes("workspace-write")

    # Unmanaged test double (launch_unit does not match host cgroup) skips readback, while managed hosts still refuse.
    fake_runner_cg = tmp_path / "runner.slice"
    fake_runner_cg.mkdir()
    (fake_runner_cg / "memory.max").write_text("max\n", encoding="ascii")
    (fake_runner_cg / "memory.swap.max").write_text("max\n", encoding="ascii")
    monkeypatch.setattr(dispatch_isolation, "own_cgroup_path", lambda **_kw: fake_runner_cg)
    scope_rec = {
        "launch_mode": "scope",
        "launch_unit": "lu-dispatch-turn-1-abcdef",
        "worker_memory_cap_bytes": 8 * 1024**3,
        "worker_memory_swap_max_bytes": 0,
    }
    monkeypatch.setattr(admission, "is_managed_host", lambda: False)
    assert worker._verify_worker_memory_cap(scope_rec, "workspace-write") is None
    monkeypatch.setattr(admission, "is_managed_host", lambda: True)
    refusal = worker._verify_worker_memory_cap(scope_rec, "workspace-write")
    assert refusal is not None and refusal.startswith("worker_memory_cap_unverified:")


@pytest.mark.parametrize(
    ("actual_max", "actual_swap", "expected_detail"),
    [
        ("max", "0", "memory.max=max"),
        (str(4 * 1024**3), "0", f"memory.max={4 * 1024**3}"),
        (str(10 * 1024**3), "max", "memory.swap.max=max"),
    ],
)
def test_supervisor_readback_mismatch_refuses_before_provider_start(
    tmp_path, monkeypatch, actual_max, actual_swap, expected_detail
):
    """Defect class: supervisor starts the provider even when its cgroup memory.max or memory.swap.max does not match."""
    from lu_machinery.dispatcher import environment
    from lu_machinery.orchestration import dispatch_isolation

    cg = tmp_path / "worker.scope"
    cg.mkdir()
    (cg / "memory.max").write_text(f"{actual_max}\n", encoding="ascii")
    (cg / "memory.swap.max").write_text(f"{actual_swap}\n", encoding="ascii")

    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    scratch_base = tmp_path / "scratch"
    scratch_base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", scratch_base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.setattr(dispatch_isolation, "own_cgroup_path", lambda **_kw: cg)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a: {})
    monkeypatch.setattr(worker, "_enforce_delivery", lambda *_a: None)

    spec = TaskSpec(
        "cap-mismatch", "claude", _OPUS, None, "workspace-write",
        tmp_path, tmp_path / "input.prompt", tasks / "cap-mismatch.result",
    )
    spec.prompt_file.write_bytes(b"prompt")
    record = store.new_record(
        spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40, {"research_owned_path": []},
    )
    record.update(
        prompt_file=str(tasks / "cap-mismatch.prompt"),
        launch_mode="scope",
        worker_memory_cap_bytes=10 * 1024**3,
        worker_memory_swap_max_bytes=0,
    )
    path = store.create(record, b"prompt")
    popen = Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)
    worker.supervise(path, {}, 10)

    popen.assert_not_called()
    settled = json.loads(path.read_text())
    assert settled["status"] == "failed"
    assert settled["never_started_reason"] == "worker_placement"
    assert settled["error"].startswith("worker_memory_cap_unverified: ")
    assert expected_detail in settled["error"]
    assert "provider_not_started" in settled["change_audit"]["gaps"]


@pytest.mark.parametrize("provider_succeeded", [False, True], ids=["provider-failed", "provider-succeeded"])
def test_supervisor_oom_attribution_on_failure_and_warning_on_success(
    tmp_path, monkeypatch, provider_succeeded
):
    """Defect class: cgroup OOM kill is misreported as generic crash/failure, or corrupts a succeeded provider's status."""
    from lu_machinery.dispatcher import environment
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.orchestration import dispatch_isolation

    cap_bytes = 10 * 1024**3
    peak_bytes = 9_950_000_000
    cg = tmp_path / "worker.scope"
    cg.mkdir()
    (cg / "memory.max").write_text(f"{cap_bytes}\n", encoding="ascii")
    (cg / "memory.swap.max").write_text("0\n", encoding="ascii")
    (cg / "memory.peak").write_text(f"{512 * 1024**2}\n", encoding="ascii")
    (cg / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n", encoding="ascii")

    events = [
        {"type": "system", "subtype": "init", "model": _OPUS},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"model": _OPUS}},
        {"type": "result", "subtype": "success", "is_error": False, "result": 'done\nchanges: "none"',
         "modelUsage": {_OPUS: {"canonicalModel": _OPUS}}},
    ]
    stream = "\n".join(map(json.dumps, events))
    # Simulate an OOM event happening in the cgroup during the provider run.
    if provider_succeeded:
        code = (
            "import pathlib, sys\n"
            "sys.stdin.read()\n"
            f"cg = pathlib.Path({str(cg)!r})\n"
            f"(cg / 'memory.peak').write_text('{peak_bytes}\\n')\n"
            "(cg / 'memory.events').write_text('low 0\\nhigh 1\\nmax 1\\noom 1\\noom_kill 1\\n')\n"
            f"print({stream!r})\n"
        )
    else:
        code = (
            "import os, pathlib, signal, sys\n"
            "sys.stdin.read()\n"
            f"cg = pathlib.Path({str(cg)!r})\n"
            f"(cg / 'memory.peak').write_text('{peak_bytes}\\n')\n"
            "(cg / 'memory.events').write_text('low 0\\nhigh 1\\nmax 1\\noom 1\\noom_kill 1\\n')\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n"
        )

    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    scratch_base = tmp_path / "scratch"
    scratch_base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", scratch_base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.setattr(dispatch_isolation, "own_cgroup_path", lambda **_kw: cg)
    monkeypatch.setattr(claude, "build", lambda spec, env: Invocation([sys.executable, "-c", code], b"", env, None))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a: {})
    monkeypatch.setattr(worker, "_enforce_delivery", lambda *_a: None)

    task_id = "oom-success" if provider_succeeded else "oom-fail"
    spec = TaskSpec(
        task_id, "claude", _OPUS, None, "workspace-write",
        tmp_path, tmp_path / "input.prompt", tasks / f"{task_id}.result",
    )
    spec.prompt_file.write_bytes(b"prompt")
    record = store.new_record(
        spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40, {"research_owned_path": []},
    )
    record.update(
        prompt_file=str(tasks / f"{task_id}.prompt"),
        launch_mode="scope",
        worker_memory_cap_bytes=cap_bytes,
        worker_memory_swap_max_bytes=0,
    )
    path = store.create(record, b"prompt")
    worker.supervise(path, {}, 10)

    settled = json.loads(path.read_text())
    assert settled["worker_memory_peak_bytes"] == peak_bytes
    assert settled["worker_memory_oom"] == {
        "oom_kill_count": 1,
        "cap_bytes": cap_bytes,
        "peak_bytes": peak_bytes,
    }
    if provider_succeeded:
        assert settled["status"] == "done"
        assert settled["error"] is None
        assert "kill_reason" not in settled
        assert settled["worker_memory_warning"].startswith("worker_memory_cap_oom:")
        assert str(cap_bytes) in settled["worker_memory_warning"]
        assert str(peak_bytes) in settled["worker_memory_warning"]
    else:
        assert settled["status"] == "failed"
        assert settled["kill_reason"] == "worker_memory_cap_oom"
        assert settled["error"].startswith("worker_memory_cap_oom:")
        assert str(cap_bytes) in settled["error"]
        assert str(peak_bytes) in settled["error"]


def test_supervisor_oom_preserves_receipt_refusal_on_provider_exit_zero_and_keeps_provider_terminal_failure(
    tmp_path, monkeypatch
):
    """Defect class: post-provider gate refusals after an earlier OOM are overwritten as worker_memory_cap_oom, or provider_terminal_failure is cleared (F2)."""
    from lu_machinery.dispatcher import environment
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.orchestration import dispatch_isolation

    cap_bytes = 10 * 1024**3
    peak_bytes = 9_900_000_000
    cg = tmp_path / "worker.scope"
    cg.mkdir()
    (cg / "memory.max").write_text(f"{cap_bytes}\n", encoding="ascii")
    (cg / "memory.swap.max").write_text("0\n", encoding="ascii")
    (cg / "memory.peak").write_text(f"{512 * 1024**2}\n", encoding="ascii")
    (cg / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n", encoding="ascii")

    events = [
        {"type": "system", "subtype": "init", "model": _OPUS},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"model": _OPUS}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "review text without verdict line",
         "modelUsage": {_OPUS: {"canonicalModel": _OPUS}}},
    ]
    stream = "\n".join(map(json.dumps, events))
    code = (
        "import pathlib, sys\n"
        "sys.stdin.read()\n"
        f"cg = pathlib.Path({str(cg)!r})\n"
        f"(cg / 'memory.peak').write_text('{peak_bytes}\\n')\n"
        "(cg / 'memory.events').write_text('low 0\\nhigh 1\\nmax 1\\noom 1\\noom_kill 1\\n')\n"
        f"print({stream!r})\n"
    )
    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    scratch_base = tmp_path / "scratch"
    scratch_base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", scratch_base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.setattr(dispatch_isolation, "own_cgroup_path", lambda **_kw: cg)
    monkeypatch.setattr(claude, "build", lambda spec, env: Invocation([sys.executable, "-c", code], b"", env, None))
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_a: {})
    monkeypatch.setattr(worker, "_enforce_delivery", lambda *_a: None)
    monkeypatch.setattr(worker, "_receipt_failure", lambda *_a, **_kw: "review_missing_verdict_line")

    spec = TaskSpec(
        "oom-receipt-refusal", "claude", _OPUS, None, "workspace-write",
        tmp_path, tmp_path / "input.prompt", tasks / "oom-receipt-refusal.result",
    )
    spec.prompt_file.write_bytes(b"prompt")
    record = store.new_record(
        spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40, {"research_owned_path": []},
    )
    record.update(
        prompt_file=str(tasks / "oom-receipt-refusal.prompt"),
        launch_mode="scope",
        worker_memory_cap_bytes=cap_bytes,
        worker_memory_swap_max_bytes=0,
    )
    path = store.create(record, b"prompt")
    worker.supervise(path, {}, 10)

    settled = json.loads(path.read_text())
    assert settled["status"] == "failed"
    assert settled["error"] == "review_missing_verdict_line"
    assert "kill_reason" not in settled
    assert settled["worker_memory_oom"]["oom_kill_count"] == 1
    assert settled["worker_memory_warning"].startswith("worker_memory_cap_oom:")

    # Direct check: provider_terminal_failure stays True when provider itself failed with OOM so merged-delivery rescue still runs.
    rec_fail = {"provider_terminal_failure": True}
    st, err = worker._apply_oom_attribution(
        rec_fail, "failed", "provider exited unsuccessfully",
        oom_kill_delta=1, cap_bytes=cap_bytes, peak_bytes=peak_bytes, provider_failed=True,
    )
    assert st == "failed" and err is not None and err.startswith("worker_memory_cap_oom:")
    assert rec_fail["provider_terminal_failure"] is True
    assert rec_fail["kill_reason"] == "worker_memory_cap_oom"


def test_optional_model_reason_is_accepted_recorded_and_keeps_advisory_binding_unchanged_when_omitted(
    tmp_path, hermetic_monitor, request, monkeypatch, capsys,
):
    """Defect class: --model-reason is rejected before rollout, silently dropped from task records or dry-run plans,
    enforced prematurely when omitted, or alters existing advisory bindings when omitted (#3103 Step 1)."""
    from lu_machinery.dispatcher import checks, cli, host_admission
    from lu_machinery.fleet import credit_lane

    roots = request.getfixturevalue("configured_roots")
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(
        git, "resolve_repo", lambda _: (roots.product, dict(key="public", github="example/public")),
    )
    monkeypatch.setattr(git, "worktree_plan", lambda *a: (tmp_path / "planned", "codex/worker", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", lambda *a, **k: None)
    monkeypatch.setattr(checks, "check_resources", lambda _: None)
    monkeypatch.setattr(credit_lane, "dispatch_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "_meter_budget", lambda *_a, **_k: (None, None, None))
    spawned: list[dict] = []

    def start(spec, record, prompt, _hard_timeout):
        store.create(record, prompt)
        record.update(pid=os.getpid(), process_start=worker._identity(os.getpid()))
        store.replace(record)
        spawned.append(record)

    monkeypatch.setattr(worker, "start", start)
    base = ["dispatch", "--agent", "sol", "--model", CURRENT_SOL, "--prompt", "Inspect the parser."]

    assert cli.main([*base, "--dry-run", "--model-reason", "caller-pin"]) == 0
    plan_with = json.loads(capsys.readouterr().out)
    assert plan_with["model_reason"] == "caller-pin"

    assert cli.main([*base, "--dry-run"]) == 0
    plan_without = json.loads(capsys.readouterr().out)
    assert "model_reason" not in plan_without

    assert cli.main([*base, "--task-id", "adm-reason-with", "--model-reason", "caller-pin"]) == 0
    capsys.readouterr()
    assert cli.main([*base, "--task-id", "adm-reason-without"]) == 0
    capsys.readouterr()

    by_id = {record["task_id"]: record for record in spawned}
    assert by_id["adm-reason-with"]["model_reason"] == "caller-pin"
    assert by_id["adm-reason-with"]["options"]["model_reason"] == "caller-pin"
    assert "model_reason" not in by_id["adm-reason-without"]
    assert "model_reason" not in by_id["adm-reason-without"]["options"]

    # Absent --model-reason stays suppressed from vars(args) so advisory bindings remain unchanged.
    parsed_without = cli.build_parser().parse_args([*base, "--task-id", "worker"])
    parsed_with = cli.build_parser().parse_args([*base, "--task-id", "worker", "--model-reason", "caller-pin"])
    assert not hasattr(parsed_without, "model_reason")
    assert parsed_with.model_reason == "caller-pin"
    bound_without, _, digest_without = checks.advisory_binding(parsed_without, b"Inspect the parser.")
    bound_with, _, digest_with = checks.advisory_binding(parsed_with, b"Inspect the parser.")
    assert "model_reason" not in bound_without
    assert bound_with["model_reason"] == "caller-pin"
    assert digest_without != digest_with


def test_trial_excludes_dry_runs_and_observes_locked_capacity_without_private_details(
    admission_dispatch, tmp_path, monkeypatch,
):
    """A preview starts the clock, or the real locked check loses its second answer or leaks the job."""
    from lu_machinery.orchestration import admission_shadow

    journal = tmp_path / "shadow"
    monkeypatch.setenv(admission_shadow.DIRECTORY_ENV, str(journal))
    path = journal / "server-full" / "decisions.jsonl"
    assert admission_dispatch.dispatch("--dry-run") == 0
    assert not path.exists()
    assert admission_dispatch.dispatch(task_id="private-job") == 0
    data = path.read_text()
    assert "private-job" not in data and "parser" not in data and str(tmp_path) not in data
    rows = [json.loads(line) for line in data.splitlines()]
    assert [row["phase"] for row in rows] == ["precheck", "evaluate", "locked"]
    assert all(row["current"] is None and "trial" in row and "reading" in row for row in rows)


def test_local_memory_observations_join_queue_refusal_and_locked_hold(write_scaler, monkeypatch):
    """The queued writer's locked refusal and successful hold lose their shared run identity."""
    from io import BytesIO

    from lu_machinery.dispatcher import host_admission, placement, queue

    submission = queue.Submission([])
    submission.pending_nonce = "ab" * 16
    monkeypatch.setattr(queue, "_spawn", lambda _: SimpleNamespace(pid=os.getpid(), stdin=BytesIO()))
    monkeypatch.setattr(queue, "_save", lambda _: None)
    ticket = dict(task_id="private-job", file="job.json", mode="workspace-write", agent="codex", model=None,
                  write=True, server=placement.MAIN, holds_back=True, waits_for=["write_workers"])
    pool = write_scaler.inputs.pool
    _fake_pool(pool / "lu-dispatch.slice", current=70, file_cache=0, high="max")
    write_scaler.occupy(1)
    with pytest.raises(host_admission.Refused) as refused:
        host_admission.check(ticket["mode"], dry_run=False, disk_guard=True,
                             run_hash=placement.run_hash(ticket["task_id"], submission.pending_nonce))
    assert refused.value.admission_record["limits_hit"] == ["write_workers"]
    ticket = submission._enqueue(ticket)
    assert ticket["run_nonce"] == submission.pending_nonce
    assert queue._main_full(ticket)
    write_scaler.occupy(0)
    assert not queue._main_full(ticket)
    initial = host_admission.evaluate(ticket["mode"], sweep=False, record_shadow=False)
    with host_admission.reserve(ticket["task_id"], ticket["mode"], initial, run_nonce=ticket["run_nonce"],
                                agent="codex", disk_guard=lambda: True) as hold:
        assert hold["run_nonce"] == ticket["run_nonce"]
        assert "memory_admission" not in hold["admission"]["psi_shadow"]
    path, = write_scaler.journal.glob("*.jsonl")
    raw = path.read_text()
    assert all(secret not in raw for secret in [ticket["task_id"], ticket["run_nonce"], str(pool)])
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [r["current_admission_decision"] for r in rows] == ["refuse", "refuse", "admit", "admit"]
    assert [r["memory_admission"] for r in rows] == [
        dict(stage=stage, rule_version="pool-headroom.v1", run_hash=placement.run_hash(hold["task_id"], hold["run_nonce"]),
             pool_high=21 * 1024**3, pool_max=23 * 1024**3, dispatch_high="max", dispatch_max=23 * 1024**3)
        for stage in ["evaluate", "queue", "queue", "locked"]
    ]


def test_precheck_and_meter_retry_without_run_stay_unattributed(write_scaler, monkeypatch):
    """An early refusal or retry cannot be linked by guessing a run from a nearby check."""
    from lu_machinery.orchestration import dispatch_admission as adm

    write_scaler.inputs.load = 10
    assert adm.precheck("workspace-write").admitted is False
    write_scaler.inputs.load = 0.25
    checks = iter([adm.MeterCheck("private-account", 1, 1, 0, adm.MeterDefer.CAP), None])
    monkeypatch.setattr(adm, "_worker_meter_check", lambda *a, **kw: next(checks))
    assert write_scaler.at(0)["admitted"]
    path, = write_scaler.journal.glob("*.jsonl")
    raw = path.read_text()
    assert "private-account" not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [r["current_admission_decision"] for r in rows] == ["refuse", "refuse", "admit"]
    early, first, retry = [r["memory_admission"] for r in rows]
    assert early == dict(stage="precheck", rule_version="pool-headroom.v1", run_hash=None,
                         pool_high=None, pool_max=None, dispatch_high=None, dispatch_max=None)
    assert first["run_hash"] is None and first["stage"] == "evaluate"
    assert retry == {**first, "stage": "retry"}

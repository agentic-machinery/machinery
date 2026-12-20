"""Exercise Claude accounting through supervisor settlement and the written task record."""

import json
import sys

import pytest

from lu_machinery.dispatcher import environment, git, store, worker
from lu_machinery.dispatcher.providers import claude
from lu_machinery.dispatcher.types import Invocation, TaskSpec

_SONNET = "claude-sonnet-5-5"
_OPUS = "claude-opus-5-5"
_USAGE = {"input_tokens": 400, "output_tokens": 200}
_MODELS = {
    _SONNET: {"inputTokens": 400, "outputTokens": 200, "costUSD": 0.0028},
    _OPUS: {"inputTokens": 500, "outputTokens": 300, "costUSD": 0.008},
}


@pytest.fixture
def settle_claude(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    (tasks / "logs").mkdir(parents=True)
    scratch_base = tmp_path / "scratch"
    scratch_base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", scratch_base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(git, "pin_settlement_registry", lambda: None)
    monkeypatch.setattr(git, "snapshot_delivery", lambda *_args: {})
    monkeypatch.setattr(worker, "_enforce_delivery", lambda *_args: None)

    def settle(events, *, cancelled=False):
        stream = "\n".join(map(json.dumps, events))
        code = f"import sys\nsys.stdin.read()\nprint({stream!r})\n"
        monkeypatch.setattr(claude, "build", lambda spec, env: Invocation([sys.executable, "-c", code], b"", env, None))
        if cancelled:
            def cancel_after_output(child, *_args, **_kwargs):
                child.wait(timeout=5)
                raise worker._Cancelled()

            monkeypatch.setattr(worker, "communicate", cancel_after_output)
        spec = TaskSpec("claude-spend", "claude", _SONNET, None, "workspace-write", tmp_path,
                        tmp_path / "input.prompt", tasks / "claude-spend.result")
        spec.prompt_file.write_bytes(b"prompt")
        record = store.new_record(spec, {"key": "public", "github": "example/repo"}, "main", "a" * 40,
                                  {"research_owned_path": []})
        record["prompt_file"] = str(tasks / "claude-spend.prompt")
        path = store.create(record, b"prompt")
        worker.supervise(path, {}, 10)
        return json.loads(path.read_text())

    return settle


def test_settlement_keeps_claude_cost_and_advisor_usage(settle_claude):
    """Defect class: terminal accounting silently drops auxiliary model usage."""
    record = settle_claude([
        {"type": "assistant", "parent_tool_use_id": None, "message": {"model": _SONNET}},
        {"type": "assistant", "parent_tool_use_id": "fixture-advisor", "message": {"model": _OPUS}},
        {"type": "result", "subtype": "success", "is_error": False, "result": 'done\nchanges: "none"',
         "usage": _USAGE, "total_cost_usd": 0.0108, "modelUsage": _MODELS},
    ])
    assert record["status"] == "done", record["error"]
    assert record["usage"] == {**_USAGE, "total_cost_usd": 0.0108, "modelUsage": _MODELS}


def test_claude_cancelled_after_partial_output_records_why_spend_is_unknown(settle_claude):
    """Defect class: interruption after a billed request leaves no accounting reason."""
    record = settle_claude([
        {"type": "assistant", "parent_tool_use_id": None,
         "message": {"id": "message-1", "model": _SONNET, "usage": _USAGE}},
    ], cancelled=True)
    assert record["status"] == "cancelled", record["error"]
    assert record["usage"] == {"claude_usage_unknown_reason": "interrupted_before_usage_collection"}

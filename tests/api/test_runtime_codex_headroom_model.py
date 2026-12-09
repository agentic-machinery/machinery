"""Regression tests for Codex runtime inventory default vs live dispatched model.

Issue #7087: ``/runtime.html`` Headroom previously queried ``?agent=codex&model=gpt-5.6-luna``
because it solely read the static registry default, while all live delegate tasks and recent
calls use ``gpt-5.6-terra``. ``/api/runtime/agents`` now reports ``last_used_model`` and
``headroom_model`` derived from live usage records, and ``runtime.html`` queries headroom
for the active model.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from lu_machinery.api.main import app
from lu_machinery.api.runtime_router import list_runtime_agents
from tests.helpers import current_sol

CURRENT_SOL = current_sol()

client = TestClient(app, raise_server_exceptions=False)


def _write_usage_record(file_path: Path, records: list[dict]) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with open(file_path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _ctx_with_batch_state_dir(batch_state_dir: Path):
    """Redirect ``ctx.roots.batch_state_dir`` for both direct calls and the client.

    ``list_runtime_agents`` resolves its usage-log directory from
    ``ctx.roots.batch_state_dir / "api_usage"`` (#7324 step 6); swapping
    ``app.state.ctx`` covers HTTP calls through ``client`` too.
    """
    base = app.state.ctx
    return base.with_roots(batch_state_dir=Path(batch_state_dir))


def test_agents_endpoint_reports_last_used_and_headroom_model(tmp_path: Path, monkeypatch) -> None:
    usage_dir = tmp_path / "api_usage"
    now = datetime.now(UTC)
    ctx = _ctx_with_batch_state_dir(tmp_path)
    monkeypatch.setattr(app.state, "ctx", ctx)

    # 1. Without usage records, last_used_model is None and headroom_model falls back to default_model.
    agents = list_runtime_agents(ctx)
    codex = next(a for a in agents if a["name"] == "codex")
    assert codex["default_model"] == CURRENT_SOL
    assert codex["last_used_model"] is None
    assert codex["headroom_model"] == CURRENT_SOL

    # 2. Write live usage record for Codex with gpt-5.6-terra.
    today_file = usage_dir / f"usage_codex-delegate_{now:%Y-%m-%d}.jsonl"
    _write_usage_record(
        today_file,
        [
            {
                "ts": (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                "agent": "codex",
                "entrypoint": "delegate",
                "model": "gpt-5.6-terra",
                "outcome": "ok",
                "duration_s": 14.2,
            }
        ],
    )

    response = client.get("/api/runtime/agents")
    assert response.status_code == 200
    agents_json = response.json()["agents"]
    codex_json = next(a for a in agents_json if a["name"] == "codex")
    assert codex_json["default_model"] == CURRENT_SOL
    assert codex_json["last_used_model"] == "gpt-5.6-terra"
    assert codex_json["headroom_model"] == "gpt-5.6-terra"


def test_runtime_agents_caches_usage_scan_and_invalidates_on_new_record(
    tmp_path: Path, monkeypatch
) -> None:
    """Defect class: repeated 7-day api_usage scan on unchanged files, or stale last_used_model after append."""
    from lu_machinery.api import runtime_router
    from lu_machinery.api.monitor_context import fixture_context

    usage_dir = tmp_path / "batch_state" / "api_usage"
    usage_dir.mkdir(parents=True)
    ctx = fixture_context(tmp_path)
    now = datetime.now(UTC)
    today_file = usage_dir / f"usage_codex-delegate_{now.strftime('%Y-%m-%d')}.jsonl"
    _write_usage_record(
        today_file,
        [
            {
                "ts": (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                "agent": "codex",
                "entrypoint": "delegate",
                "model": "gpt-6.2-sol",
                "outcome": "ok",
                "duration_s": 5.0,
            }
        ],
    )
    runtime_router._LAST_USED_MODELS_CACHE.clear()
    reads = 0
    real_iter_file = runtime_router._iter_usage_file_records

    def spy_iter_file(path, sink):
        nonlocal reads
        reads += 1
        return real_iter_file(path, sink)

    monkeypatch.setattr(runtime_router, "_iter_usage_file_records", spy_iter_file)

    assert runtime_router._last_used_agent_models(ctx=ctx)["codex"] == "gpt-6.2-sol"
    assert reads == 1
    assert runtime_router._last_used_agent_models(ctx=ctx)["codex"] == "gpt-6.2-sol"
    assert reads == 1

    with today_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                    "agent": "codex",
                    "entrypoint": "delegate",
                    "model": "gpt-6-luna",
                    "outcome": "ok",
                    "duration_s": 3.0,
                }
            )
            + "\n"
        )
    assert runtime_router._last_used_agent_models(ctx=ctx)["codex"] == "gpt-6-luna"
    assert reads == 2

"""CLI subprocess tests for lu_machinery.api.project_state_local (#7188)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lu_machinery.api import config, project_state_local
from tests.api.test_project_state_collect import _git, _init_repo, write_fake_lsof

LOCAL_CLI_MODULE = "lu_machinery.api.project_state_local"


def _hermetic_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """Service probes see an injected lsof and lane usage is off: no live host probing (#8591)."""
    env = {
        **os.environ,
        "LEARN_UKRAINIAN_INFRA_PRIVATE_ROOT": str(tmp_path / "no-private-checkout"),
        "MONITOR_PROJECT_STATE_LANE_USAGE": "0",
        **extra,
    }
    if "SVC_LSOF_BIN" not in extra:
        env["SVC_LSOF_BIN"] = str(write_fake_lsof(tmp_path))
    return env


@pytest.fixture
def unresolvable_api_listener(tmp_path: Path) -> Iterator[subprocess.Popen[bytes]]:
    """A process that looks like the api service but runs from a checkout with no HEAD."""
    unborn = tmp_path / "unborn-checkout"
    unborn.mkdir()
    _git(unborn, "init", "-b", "main")
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "lu_machinery.api.main:app"],
        cwd=unborn,
    )
    try:
        yield process
    finally:
        process.kill()
        process.wait(timeout=10)


def test_project_state_local_collect_reports_unresolvable_running_service(
    tmp_path: Path,
    unresolvable_api_listener: subprocess.Popen[bytes],
) -> None:
    """#8591: the issue's failing case — collect succeeds and names the unresolved service."""
    fixture_repo = _init_repo(tmp_path)
    fake_lsof = write_fake_lsof(
        tmp_path,
        listener_pid=unresolvable_api_listener.pid,
        cwd=tmp_path / "unborn-checkout",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            LOCAL_CLI_MODULE,
            "--host-id",
            "mac-operator",
            "--repo-root",
            str(fixture_repo),
            "collect",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=tmp_path,
        env=_hermetic_env(tmp_path, SVC_LSOF_BIN=str(fake_lsof)),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    services = {row["name"]: row for row in json.loads(result.stdout)["services"]}
    assert services["api"]["state"] == "running"
    assert services["api"]["serving_mode"] == "unknown"
    assert services["api"]["unresolved_reason"] == "head_unresolvable"
    assert services["api"]["checkout_sha"] is None
    assert {services[name]["state"] for name in ("sources", "astro")} == {"stopped"}


def test_the_report_omits_running_work_and_ingest_ignores_a_legacy_running_work_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: project_state_local still attaches running_work to project-state reports, or Monitor refuses an
    older reporter carrying running_work with 422 instead of ignoring and dropping the field."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lu_machinery.api import project_state_router, project_state_store
    from lu_machinery.api.monitor_context import fixture_context

    tasks = tmp_path / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "helper.json").write_text(json.dumps({
        "task_id": "helper", "schema_version": 2, "agent": "codex", "status": "running", "pid": os.getpid(),
        "run_nonce": "helper", "started_at": datetime.now(UTC).isoformat(),
    }), encoding="utf-8")
    monkeypatch.setattr(config, "BATCH_STATE_DIR", tasks.parent)
    monkeypatch.setenv("MONITOR_PROJECT_STATE_LANE_USAGE", "0")
    monkeypatch.setenv("SVC_LSOF_BIN", str(write_fake_lsof(tmp_path)))
    received: list[dict] = []

    def post(_url: str, document: dict, *, timeout_s: float) -> tuple[int, str]:
        received.append(json.loads(json.dumps(document)))
        return 200, "{}"

    monkeypatch.setattr(project_state_local, "_post_json", post)
    assert project_state_local.main(["--host-id", "mac-operator", "--repo-root", str(_init_repo(tmp_path)), "report"]) == 0
    assert len(received) == 1
    assert "running_work" not in received[0]
    assert [row["id"] for row in received[0]["workers"]] == ["helper"]

    # An older reporter that still sends running_work must be accepted (200, not 422) and running_work must not be stored.
    ctx = fixture_context(tmp_path)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(project_state_router.router, prefix="/api/fleet")
    monkeypatch.setattr(project_state_router, "_direct_loopback_peer", lambda _req: True)
    monkeypatch.setattr(project_state_router, "allowed_reporter_host_ids", lambda _ctx: {"mac-operator"})
    monkeypatch.setattr(project_state_router, "mirror_pushed_reports", lambda *_a: None)
    legacy_payload = {
        **received[0],
        "running_work": {"complete": True, "queue_readable": True, "items": [{"id": "helper", "state": "working"}]},
    }
    resp = TestClient(app).post("/api/fleet/projects/v1/report", json=legacy_payload)
    assert resp.status_code == 200, resp.text
    stored = project_state_store.get_live_report("mac-operator", store=ctx.stores.report_store)
    assert stored is not None and "running_work" not in stored.document

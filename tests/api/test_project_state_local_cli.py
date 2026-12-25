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


@pytest.mark.parametrize("refusal", [None, 422, 413])
def test_the_report_carries_the_own_running_list_and_a_monitor_that_refuses_it_still_gets_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: int | None,
) -> None:
    """Defect class: the report lacks the tasks of its own store, or a Monitor of an older release, which refuses an
    unknown key, or one for which the list is too large, loses the whole server."""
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
        return (refusal, "refused") if refusal and "running_work" in document else (200, "{}")

    monkeypatch.setattr(project_state_local, "_post_json", post)
    assert project_state_local.main(["--host-id", "mac-operator", "--repo-root", str(_init_repo(tmp_path)), "report"]) == 0
    assert [(row["id"], row["state"]) for row in received[0]["running_work"]["items"]] == [("helper", "working")]
    assert ["running_work" in report for report in received] == ([True, False] if refusal else [True])
    assert [row["id"] for row in received[-1]["workers"]] == ["helper"]

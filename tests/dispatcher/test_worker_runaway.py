"""Drive the worker watchdog against cgroup files without putting any load on the host."""

import json
import os
import signal
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime import watchdog as runtime_watchdog
from lu_machinery.dispatcher import placement, store, watchdog, worker
from lu_machinery.orchestration import dispatch_isolation
from tests.dispatcher.test_claude_usage_record import settle_claude as settle_claude
from tests.dispatcher.test_placement_dispatch import PEER, TASK
from tests.dispatcher.test_placement_dispatch import world as world
from tests.helpers.product_tree import configured_roots as configured_roots


@pytest.mark.parametrize("children, refused", [(False, False), (True, False), (False, True)],
                         ids=["provider", "agy-child-wait", "unconfirmed-stop"])
def test_runaway_stops_the_scope_at_the_configured_delta_before_a_provider_retry(
    tmp_path, monkeypatch, settle_claude, hermetic_monitor, children, refused,
):
    """A restart between sweeps or a refused signal must not look like a confirmed stop."""

    config = Path(os.environ["LU_CONFIG_DIR"]) / "admission_limits.json"
    config.write_text(json.dumps({"admission": {"worker_oom_kill_limit": 101}}))
    config.chmod(0o600)
    group = tmp_path / "worker.scope"
    group.mkdir()
    events = group / "memory.events"
    events.write_text("oom_kill 70\n")
    (group / "pids.current").write_text("1899\n")
    monkeypatch.setattr(dispatch_isolation, "own_cgroup_path", lambda: group)
    create = store.new_record
    monkeypatch.setattr(store, "new_record", lambda *a, **kw: dict(create(*a, **kw), launch_mode="scope"))
    monkeypatch.setattr(worker, "_raise_child_oom_score_adj", lambda pid: None)
    survivors = iter([[101]] if refused else [[101], [102], []])

    def sweep(record):
        remaining = next(survivors)
        return SimpleNamespace(ok=not remaining, survivors=remaining, unsignalled=remaining if refused else [])

    monkeypatch.setattr(worker, "_end_own_scope", sweep)
    clock = SimpleNamespace(monotonic=lambda: clock.now, now=0)
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    monkeypatch.setattr(watchdog, "time", clock)
    monkeypatch.setattr(runtime_watchdog, "time", clock)
    monkeypatch.setattr(worker, "time", clock)
    monkeypatch.setattr(watchdog, "_recover_stopped_groups", lambda *args: None)
    samples = iter([84, None, 170, 171])
    if children:
        follow = worker._agy_follow_up
        monkeypatch.setattr(worker, "_agy_follow_up", lambda spec, *a, **kw: follow(replace(spec, agent="agy"), *a, **kw))
        monkeypatch.setattr(worker, "_running_children", lambda record: ["still-running"])

    def wait(timeout):
        if child.returncode is not None:
            return child.returncode
        clock.now += 2
        count = next(samples, -1)
        if count == -1:
            child.returncode = 1
            return 1
        events.write_text("" if count is None else f"oom_kill {count}\n")
        if children and count == 171:
            child.returncode = 0
            return 0
        raise subprocess.TimeoutExpired("stand-in", timeout)

    child = SimpleNamespace(pid=12345, wait=wait, returncode=None,
                            send_signal=lambda sig: setattr(child, "returncode", -sig))
    monkeypatch.setattr(worker, "subprocess", SimpleNamespace(Popen=lambda *a, **kw: child, TimeoutExpired=subprocess.TimeoutExpired))
    result = settle_claude([])
    assert (result["status"], result.get("kill_reason")) == ("failed", "worker_runaway"), result["error"]
    assert child.returncode == (0 if children else -signal.SIGTERM)
    assert list(survivors) == []
    assert result["worker_runaway"].pop("stop_unconfirmed", False) is refused
    assert result["worker_runaway"] == {"oom_kill_count": 101, "tasks_current": 1899, "limit": 101}
    assert not result.get("provider_terminal_failure") and not result.get("claude_login_retry")
    assert result["duration_s"] < 120


def test_worker_runaway_does_not_count_as_a_model_or_account_failure(tmp_path):
    """Fast dispatch stops cannot trip a lane's spawn or formal review breaker."""
    from lu_machinery.api.lane_health import scan_lane_health

    for n in range(2):
        for review in (True, False):
            record = dict(schema_version=2, agent="claude", claude_account="a", started_at=store.now(),
                          status="failed", duration_s=5, returncode=-15, kill_reason="worker_runaway",
                          require_review_verdict=review, task_id=f"runaway-{n}-{review}")
            (tmp_path / f"{record['task_id']}.json").write_text(json.dumps(record))
    scan = scan_lane_health(tmp_path)
    assert scan.observed
    assert scan.health_for("claude")["consecutive_failures"] == 0
    assert "claude:a" not in scan.formal_review_pools


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize("runaway", [True, False], ids=["watchdog-stop", "ordinary-provider-exit"])
def test_placed_runaway_uses_the_peer_limit_and_ignores_partial_provider_output(world, tmp_path, monkeypatch, runaway):
    """A peer stop must survive import, and a provider exit with a lookalike diagnostic cannot invent a stop."""
    def launch(h, n):
        run = world.hands.runs[h]
        peer = tmp_path / "peer"
        out = peer / "out"
        out.mkdir(parents=True)
        events = peer / "memory.events"
        events.write_text("oom_kill 0\n")
        (peer / "pids.current").write_text("1789\n")
        config = peer / "config"
        config.mkdir(mode=0o700)
        limits = config / "admission_limits.json"
        limits.write_text(json.dumps({"admission": {"worker_oom_kill_limit": 80}}))
        limits.chmod(0o600)
        child = SimpleNamespace(pid=None, returncode=None, terminate=lambda: setattr(child, "returncode", -15))
        sandbox = SimpleNamespace(kill=lambda: setattr(child, "returncode", child.returncode or -9))

        def wait(timeout):
            events.write_text(f"oom_kill {83 if runaway else 14}\n")
            child.wait = lambda timeout: setattr(child, "returncode", child.returncode or 125)
            raise subprocess.TimeoutExpired("stand-in", timeout)

        def launch_child(*args, stderr, **kwargs):
            if not runaway:
                stderr.write(b"\nworker_runaway 14 1789 10")
            return child

        child.wait = wait
        blobs = {name: bytes(item[2]) for name, item in run.puts.items()}
        with monkeypatch.context() as unit:
            unit.setenv("LU_CONFIG_DIR", str(config))
            unit.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(peer))
            unit.setenv(worker.ownership.TASK_ID_ENV, TASK)
            unit.setattr(worker.os, "umask", lambda _: 0o077)
            unit.setattr(worker, "_build_invocation", lambda *a, **kw: worker.Invocation(["fixture"], None, {}, None))
            unit.setattr(worker.providers, "read_only_refusal", lambda *a: None)
            unit.setattr(worker, "_boundary_invocation", lambda spec, inv, *a, **kw: inv)
            unit.setattr(worker, "psutil", SimpleNamespace(Process=lambda pid: SimpleNamespace(children=lambda: [sandbox]), Error=OSError))
            unit.setattr(worker, "subprocess", SimpleNamespace(Popen=launch_child, TimeoutExpired=subprocess.TimeoutExpired))
            unit.setattr(dispatch_isolation, "own_cgroup_path", lambda: peer)
            code = worker.run_placed_provider(task_id=TASK, run_nonce=run.nonce, launch_number=n,
                                              worktree=world.repo, run_dir=out, peer_state=peer, blobs=blobs)
        interrupted = child.returncode == -15
        receipt = {"schema": 1, "task_id": TASK, "mode": "read-only", "status": "interrupted" if interrupted else "ran",
                   "canary": {"passed": True}, "import": {"status": "unchanged"},
                   "launch_id": f"{TASK}:{run.nonce}:{n}"}
        if interrupted:
            receipt["reason"] = "cancelled"
        else:
            assert child.returncode == (-9 if runaway else 125)
        return placement.FakeProvider(
            {"stdout": b'{"type":"turn.completed"}\n', "final": b'Finished\nchanges: "none"',
             "stderr": (out / "stderr").read_bytes(), "receipt": json.dumps(receipt).encode()},
            exit_status=code, memory={"oom_kill": 85 if runaway else 14, "memory_peak_bytes": 1000, "memory_max_bytes": 1000},
        )

    world.hands.provider = launch
    world.enable()
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    result = world.supervise()
    if not runaway:
        assert result.get("kill_reason") != "worker_runaway"
        assert result["worker_memory_oom"]["oom_kill_count"] == 14
        return
    assert (result["status"], result.get("kill_reason")) == ("failed", "worker_runaway"), result["error"]
    assert result["worker_runaway"] == {"oom_kill_count": 83, "tasks_current": 1789, "limit": 80}

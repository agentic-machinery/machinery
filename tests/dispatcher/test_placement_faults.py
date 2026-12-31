"""Step 0a fault harness for the placement protocol (design v10), on an in-process remote host.

Each test names the advisor finding it proves (``sol-<round>.<n>``) and the defect class it catches. No second
server, SSH or real provider runs: ``InProcessHands`` stands in for the remote side and a fake clock for time.
"""

from __future__ import annotations

import fcntl
import hashlib
import itertools
import json
import os
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from lu_machinery.dispatcher import placement as pl

TASK = "cto-test-run"
NONCE = "0123456789abcdef0123456789abcdef"
SERVER = "server2"
SENDER = TASK
RECIPIENT = "claude-cto"
TASK_RECORD = {"parent_task_id": RECIPIENT}
KEY = f"dispatch-final:{TASK}:{NONCE}"
SPEC = {"branch": "review/x", "origin_url": "https://github.com/org/repo.git", "head": "a" * 40, "base": "b" * 40}


@pytest.fixture
def launch(tmp_path, monkeypatch):
    from lu_machinery.dispatcher.types import TaskSpec

    monkeypatch.setattr(pl.write_boundary, "github_networks", lambda: ("192.0.2.0/24",))
    prompt = tmp_path / f"{TASK}.prompt"
    prompt.write_bytes(b"Read the input")
    spec = TaskSpec(TASK, "codex", "model", "high", "workspace-write", tmp_path, prompt, tmp_path / "final")
    record = dict(run_nonce=NONCE, hard_timeout=120, silence_timeout=60, initial_response_timeout=10)
    return spec, record


@pytest.mark.parametrize("agent", sorted(pl.PLACED_AGENTS))
def test_placed_build_receives_all_ordered_deadlines(launch, tmp_path, monkeypatch, agent):
    """The peer used to give the watchdog the order but send providers their defaults."""
    from lu_machinery.dispatcher import checks, worker

    spec, record = launch
    spec = replace(spec, mode="read-only", agent=agent)
    record.update(hard_timeout=90.5, silence_timeout=0, initial_response_timeout=17)
    blobs = pl.launch_blobs(spec, record)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(checks, "check_model_admission", lambda *_: None)
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)

    def build(spec, **kwargs):
        assert worker.deadlines(spec.options) == (90.5, 0, 17)
        raise pl.PlacementError("reached_provider_build")

    monkeypatch.setattr(worker, "_build_invocation", build)
    with pytest.raises(pl.PlacementError, match="reached_provider_build"):
        worker.run_placed_provider(task_id=TASK, run_nonce=NONCE, launch_number=1, worktree=tmp_path / "repo",
                                   run_dir=out, peer_state=tmp_path, blobs=blobs)


@pytest.mark.parametrize("field", ["hard_timeout", "silence_timeout", "initial_response_timeout"])
@pytest.mark.parametrize("loss", ["record", "wire", "provider"])
def test_placed_deadline_loss_refused_before_build(launch, tmp_path, monkeypatch, field, loss):
    """Even a missing option whose default matches the order must prevent provider startup."""
    from lu_machinery.dispatcher import checks, worker

    spec, record = launch
    spec = replace(spec, mode="read-only")
    record.update(hard_timeout=7200, silence_timeout=3600, initial_response_timeout=600)
    if loss == "record":
        del record[field]
        with pytest.raises(pl.PlacementError, match=f"placement_invalid_{field}"):
            pl.launch_blobs(spec, record)
        return
    blobs = pl.launch_blobs(spec, record)
    if loss == "wire":
        request = json.loads(blobs["spec"])
        del request[field]
        blobs["spec"] = json.dumps(request).encode()
    else:
        original = worker._spec

        def drop_limit(*args):
            rebuilt = original(*args)
            rebuilt.options.pop(field, None)
            return rebuilt

        monkeypatch.setattr(worker, "_spec", drop_limit)
    monkeypatch.setattr(checks, "check_model_admission", lambda *_: None)
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
    monkeypatch.setattr(worker, "_build_invocation", lambda *a, **kw: pytest.fail("unbounded launch"))
    out = tmp_path / "out"
    out.mkdir()
    reason = f"placement_invalid_{field}" if loss == "wire" else f"placement_provider_{field}_mismatch"
    with pytest.raises(pl.PlacementError, match=reason):
        worker.run_placed_provider(task_id=TASK, run_nonce=NONCE, launch_number=1, worktree=tmp_path / "repo",
                                   run_dir=out, peer_state=tmp_path, blobs=blobs)


def test_empty_launch_keeps_original_wire_fields_and_budget_charges_all_blobs(launch):
    spec, record = launch
    spec.options.update(research_task_family="code", research_track="ordinary", language_lane="False")
    original = pl.launch_blobs(spec, record)
    assert set(original) == {"prompt", "spec"}
    assert set(json.loads(original["spec"])["options"]) == {"placement_github_networks"}
    assert not {"owned_paths", "staged_inputs"} & pl.validate_request(original, TASK, NONCE).keys()
    schema = spec.prompt_file.with_suffix(".schema")
    schema.write_bytes(b"{}")
    spec.options.update(output_schema_path=str(schema), output_schema_sha256=pl._sha256(b"{}"))
    root = spec.prompt_file.with_suffix(".inputs")
    root.mkdir()
    (root / "zero").touch()
    blobs = pl.launch_blobs(spec, record)
    size = sum(map(len, blobs.values()))
    assert pl.launch_blobs(spec, record, budget=size) == blobs
    assert pl.validate_request(blobs, TASK, NONCE, put_quota_bytes=size)["staged_inputs"][0]["bytes"] == 0
    with pytest.raises(pl.PlacementError, match="upload budget"):
        pl.launch_blobs(spec, record, budget=size - 1)
    with pytest.raises(pl.PlacementError, match="placement_request_invalid"):
        pl.validate_request(blobs, TASK, NONCE, put_quota_bytes=size - 1)


def test_manifest_and_owned_scope_reject_unsafe_names_on_both_ends(launch):
    spec, record = launch
    root = spec.prompt_file.with_suffix(".inputs")
    root.mkdir()
    (root / "safe").write_bytes(b"abc")
    blobs = pl.launch_blobs(spec, {**record, "owned_paths": ["docs/", "example.py"]})
    request = pl.validate_request(blobs, TASK, NONCE)
    assert request["owned_paths"] == ["docs/", "example.py"]
    entry, = request["staged_inputs"]
    for path in ("", ".", "./x", "a//b", "a/../x", "/x", ".git/config", "a/.git/x", "a\\b", "C:/x",
                 "bad\0", "bad\nx", "bad\u202e", "bad\u2028", "bad\udc80", 1, None):
        with pytest.raises(pl.PlacementError, match="invalid owned_paths"):
            pl.launch_blobs(spec, {**record, "owned_paths": [path]})
        for change in ({"owned_paths": [path]}, {"staged_inputs": [{**entry, "path": path}]}):
            with pytest.raises(pl.PlacementError, match="placement_request_invalid"):
                pl.validate_request({**blobs, "spec": json.dumps({**request, **change}).encode()}, TASK, NONCE)


def test_manifest_tampering_refused_before_creating_peer_state(launch, tmp_path):
    from lu_machinery.dispatcher import worker

    spec, record = launch
    root = spec.prompt_file.with_suffix(".inputs")
    root.mkdir()
    (root / "a").write_bytes(b"x")
    (root / "b").write_bytes(b"y")
    blobs = pl.launch_blobs(spec, record)
    request = pl.validate_request(blobs, TASK, NONCE)
    a, b = request["staged_inputs"]
    out = tmp_path / "out"
    out.mkdir()
    bad = [{**blobs, "staged-input-1": b"x"}, {**blobs, "staged-input-2": b""},
           {k: v for k, v in blobs.items() if k != "staged-input-0"}, {**blobs, "spec": b"{"}]
    for change in ({"index": False}, {"index": 1}, {"bytes": True}, {"bytes": 0}, {"sha256": "0" * 64},
                   {"path": "b"}, {"path": "b/sub"}, {"extra": True}):
        bad.append({**blobs, "spec": json.dumps({**request, "staged_inputs": [{**a, **change}, b]}).encode()})
    for change in ({"staged_inputs": None}, {"staged_inputs": [a] * (pl.MAX_STAGED_FILES + 1)}, {"owned_paths": "a"}):
        bad.append({**blobs, "spec": json.dumps({**request, **change}).encode()})
    for changed in bad:
        assert pl.inputs_digest(changed) != pl.inputs_digest(blobs)
        with pytest.raises(pl.PlacementError) as error:
            worker.run_placed_provider(task_id=TASK, run_nonce=NONCE, launch_number=1, worktree=tmp_path / "repo",
                                       run_dir=out, peer_state=tmp_path, blobs=changed)
        assert error.value.code == "placement_request_invalid"
        assert not (out / ".task").exists()


class FakeClock(pl.Clock):
    def __init__(self) -> None:
        self.t = 1000.0
        super().__init__(now=lambda: self.t, wall=lambda: 1_700_000_000.0 + self.t, sleep=self._sleep)

    def _sleep(self, seconds: float) -> None:
        self.t += seconds


class Killed(BaseException):
    """The supervisor dies here (SIGKILL stand-in): nothing after this line runs."""


class FakeFleet:
    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.messages: list[tuple[str, str, str]] = []

    def publish(self, key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        if self.mode == "kill_before_commit":
            raise Killed
        if self.mode == "refuse":
            raise pl.PublishRefused("recipient_unknown")
        self.messages.append((key, channel, body))
        if self.mode == "kill_after_commit":
            raise Killed
        return f"msg-{len(self.messages)}"


def receipt(n: int = 1, *, task: str = TASK, nonce: str = NONCE) -> bytes:
    return json.dumps({
        "schema": 1, "task_id": task, "mode": "read-only", "status": "ran", "canary": {"passed": True},
        "import": {"status": "unchanged"}, "launch_id": f"{task}:{nonce}:{n}"}).encode()


def delivery(*, key: str = KEY) -> bytes:
    return json.dumps({"key": key, "channel": "cto", "sender": SENDER, "recipient": RECIPIENT,
                       "body": "review verdict"}).encode()


def outputs(n: int = 1, **overrides: bytes) -> dict[str, bytes]:
    files = {"stdout": b"provider stdout\n" * 20, "stderr": b"", "final": b'{"verdict": "APPROVE"}',
             pl.RECEIPT_BLOB: receipt(n), pl.DELIVERY_BLOB: delivery()}
    files.update(overrides)
    return files


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings() -> pl.PlacementSettings:
    return pl.PlacementSettings(enabled=True, chunk_bytes=64, import_free_floor_bytes=1, import_seconds=600.0,
                                retry_interval_s=1.0, unreachable_grace_s=10.0)


class World:
    def __init__(self, tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings,
                 provider: pl.FakeProvider | None = None, *, prepare: bool = True,
                 task_record: dict | None = None) -> None:
        self.state = tmp_path / "tasks"
        self.state.mkdir()
        self.clock = clock
        self.settings = settings
        self.provider = provider or pl.FakeProvider(outputs())
        self.record_lock = self.state / f"{TASK}.{NONCE}.placement.json.lock"
        self.hands = pl.InProcessHands(SERVER, provider=lambda h, n: self.provider, clock=clock,
                                       forbidden_locks=[self.record_lock])
        self.fleet = FakeFleet()
        self.index = pl.ChargeIndex(self.state)
        self.h = self.hands.add_run(TASK, NONCE)
        self.run = pl.PlacementRun.create(
            self.state, task_record=TASK_RECORD if task_record is None else task_record, task_id=TASK, nonce=NONCE,
            server=SERVER, mode="read-only", hard_deadline=clock.wall() + 3600, hands=self.hands, settings=settings,
            clock=clock, publisher=self.fleet)
        self.final = self.state / f"{TASK}.out" / "final.json"
        if prepare:
            assert self.run.prepare(SPEC) is True

    def record(self) -> dict:
        return self.run.read()


@pytest.fixture
def world(tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings) -> World:
    return World(tmp_path, clock, settings)


def finish(world: World, n: int = 1) -> int:
    child = world.run.start(n, "inputs")
    assert child is not None
    return child.wait(timeout=5)


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
@pytest.mark.parametrize("healthy,reason", [(False, "placement_sources_unavailable"),
                                             (True, "placement_sources_binding_invalid")])
def test_peer_refuses_lost_tunnel_or_unbound_product_before_provider_setup(
    launch, tmp_path, monkeypatch, mode, healthy, reason,
):
    """A queued task needs a fresh probe and trusted tool policy. The task clone cannot supply that policy."""
    from lu_machinery.dispatcher import hands_serve, worker
    from tests.dispatcher.conftest import CURRENT_SOL

    spec, record = launch
    spec = replace(spec, mode=mode, model=CURRENT_SOL, options={"research_track": "l2-uk-a1"})
    blobs = pl.launch_blobs(spec, record)
    assert pl.validate_request(blobs, TASK, NONCE)["options"]["research_track"] == "l2-uk-a1"
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(hands_serve, "sources_available", lambda: healthy)
    monkeypatch.delenv(pl.write_boundary.PLACEMENT_HOST_CONTEXT_ENV, raising=False)
    monkeypatch.setattr(worker, "_build_invocation", lambda *_a, **_kw: pytest.fail("unexpected provider"))
    with pytest.raises(pl.PlacementError, match=reason):
        worker.run_placed_provider(task_id=TASK, run_nonce=NONCE, launch_number=1, worktree=tmp_path / "repo",
                                   run_dir=out, peer_state=tmp_path, blobs=blobs)


@pytest.mark.parametrize("count", [True, -1, "1", None, 0, 3])
def test_placed_recovery_never_promotes_invalid_or_missing_call_counts(world, count):
    """Only nonnegative integers from the verified launch survive recovery and only a positive count records."""
    from lu_machinery.dispatcher import worker
    from lu_machinery.review import record_cf_verdict

    bound = json.loads(receipt())
    bound["sources"] = {"completed": count}
    world.provider = pl.FakeProvider(outputs(receipt=json.dumps(bound).encode()))
    assert finish(world) == 0
    record = {"review_profile": "ukrainian", "placement": {}}
    worker._project_placement(record, world.record())
    if type(count) is int and count >= 0:
        assert record["sources_mcp_call_count"] == count
    else:
        assert "sources_mcp_call_count" not in record
    if count == 3:
        record_cf_verdict._require_sources_mcp_calls(record)
    else:
        with pytest.raises(record_cf_verdict.RecordError, match="Sources MCP"):
            record_cf_verdict._require_sources_mcp_calls(record)


@pytest.mark.parametrize("tamper", [False, True])
def test_placed_claude_review_requires_capture_bound_to_its_receipt(world, tamper):
    """A missing or mismatched relay trace cannot support Ukrainian claims at recording time."""
    from lu_machinery.dispatcher import worker
    from lu_machinery.dispatcher.types import TaskSpec
    from lu_machinery.review import record_cf_verdict

    capture = b'{"tool":"reader","arguments":{},"result":{"content":[]}}\n'
    receipt_doc = json.loads(receipt())
    receipt_doc["sources"] = {"completed": 1, "capture_sha256": pl._sha256(capture)}
    files = outputs(receipt=json.dumps(receipt_doc).encode())
    files[pl.SOURCES_BLOB] = capture + (b" " if tamper else b"")
    world.provider = pl.FakeProvider(files)
    child = world.run.start(1, "inputs")
    assert child is not None and child.wait(timeout=5) == 0
    record = {"agent": "claude", "run_nonce": NONCE, "placement": {}, "review_profile": "ukrainian"}
    spec = TaskSpec(TASK, "claude", "model", "high", "read-only", world.state, world.state / "prompt",
                    world.state / "final", options={"review_profile": "ukrainian"})
    (world.state / "logs").mkdir()
    args = (world.run, spec, record, child, world.state / "out", world.state / "err", None)
    if tamper:
        with pytest.raises(pl.PlacementImportRefused, match="sources_capture_mismatch"):
            worker._settle_placed_provider(*args)
        assert not list((world.state / "logs").iterdir())
    else:
        worker._settle_placed_provider(*args)
        worker._project_placement(record, world.record())
        events = record_cf_verdict._retained_relay_sources(record, TASK, world.state)
        assert events and events[0]["tool"] == "reader"


def test_sol9_r0_disabled_setting_reads_no_snapshot_and_refuses_placed_runs(tmp_path: Path) -> None:
    """sol-9 R0–R2: a packaged default must not reach remote execution (no snapshot = no SSH session)."""
    calls: list[int] = []
    off = pl.PlacementSettings()
    assert off.enabled is False
    decision = pl.place(off, task_class=pl.ClassReserve("review", 1), snapshots=lambda: calls.append(1) or {},
                        quarantined=lambda s: False, now=0.0)
    assert (decision.server, decision.reason, calls) == ("main", "placement: off", [])
    with pytest.raises(pl.PlacementError, match="placement_disabled"):
        pl.PlacementRun.create(tmp_path, task_record=TASK_RECORD, task_id=TASK, nonce=NONCE, server=SERVER,
                               mode="read-only", hard_deadline=0.0, hands=pl.InProcessHands(SERVER), settings=off)


def test_sol9_r0_canary_without_override_refused_before_any_snapshot(settings: pl.PlacementSettings) -> None:
    """sol-9 R0–R2: an unapproved canary request must be refused with zero snapshot (SSH) calls."""
    calls: list[int] = []
    for config in (pl.PlacementSettings(), settings):
        with pytest.raises(pl.PlacementError, match=r"placement_(disabled|canary_refused)"):
            pl.place(config, task_class=pl.ClassReserve("review", 1),
                     snapshots=lambda: calls.append(1) or {}, quarantined=lambda s: False, now=0.0, canary=True)
    assert calls == []


def test_settings_unknown_key_or_wrong_type_is_refused_not_ignored() -> None:
    """Design charter rule 7 (fail closed): a typo or a string "true" must not silently keep or flip placement."""
    for raw in ({"enabeld": True}, {"enabled": "true"}, {"chunk_bytes": 0}, {"chunk_bytes": 1.5}):
        with pytest.raises(pl.PlacementError, match="placement_settings_invalid"):
            pl.PlacementSettings.from_mapping(raw)
    assert pl.PlacementSettings.from_mapping(None).enabled is False


# ---------------------------------------------------------------------------------------- balancer, charges


def _snap(server: str, *, at: float = 100.0, mem: int = 8, weight: str = "prefer", hello: bool = True,
          psi_avg10: float | None = 0.0, psi_avg60: float | None = 0.0,
          psi_age_s: float | None = 0.0,
          models: frozenset[str] | None = None, accounts: frozenset[str] | None = None) -> pl.Snapshot:
    return pl.Snapshot(
        server, at, hello, mem, weight, frozenset({"review"}), models=models, accounts=accounts,
        memory_psi_some_avg10=psi_avg10, memory_psi_some_avg60=psi_avg60,
        memory_psi_some_avg300=0.0 if psi_avg10 is not None else None,
        memory_psi_some_total=0 if psi_avg10 is not None else None,
        memory_psi_age_s=psi_age_s,
    )


def test_sol7_1_missing_or_stale_snapshot_is_ineligible_not_spare_capacity(settings: pl.PlacementSettings) -> None:
    """sol-7.1: unknown inventory or stale telemetry must refuse placement, never read as free capacity."""
    cls = pl.ClassReserve("review", 1)
    snaps = {"main": _snap("main", mem=2, weight="normal"), "server2": _snap("server2", at=10.0),
             "server3": None, "server4": _snap("server4", hello=False)}
    decision = pl.place(settings, task_class=cls, snapshots=lambda: snaps, quarantined=lambda s: False, now=100.0)
    assert decision.server == "main"
    assert decision.refused == {"server2": "snapshot_stale", "server3": "snapshot_missing",
                                "server4": "hello_mismatch"}
    fresh = {**snaps, "server2": _snap("server2", at=95.0)}
    assert pl.place(settings, task_class=cls, snapshots=lambda: fresh, quarantined=lambda s: False, now=100.0).server == "server2"


def test_a_covered_charge_that_closes_gives_its_reading_no_extra_room(world: World) -> None:
    """Defect class: a finished worker's charge closes between planning and reservation, and two dispatches that
    planned on one reading with room for one worker are both admitted (#2960)."""
    index = pl.ChargeIndex(pl.state_directory(world.state))
    index.durable_root.mkdir()
    index.open(pl.Charge(SERVER, "settling-task", NONCE, pl.run_hash("settling-task", NONCE), 1, "x"))
    covered = index.names(SERVER)  # both dispatches read the peer's memory here
    index.remove(SERVER, "settling-task", NONCE)
    pl.reserve_slot(world.state, SERVER, 1, TASK, NONCE, lambda: None, covered)
    with pytest.raises(pl.PlacementError, match=f"{SERVER}: does_not_fit"):
        pl.reserve_slot(world.state, SERVER, 1, "second-task", NONCE, lambda: None, covered)
    assert index.count(SERVER) == 1


def test_sol9_b1_open_charges_take_the_measured_room_even_for_terminal_records(
        world: World, settings: pl.PlacementSettings) -> None:
    """sol-9 B1 / sol-10.3: a charge kept open by a terminal or unreachable record must still take its room."""
    index = pl.ChargeIndex(pl.state_directory(world.state))
    index.durable_root.mkdir()
    index.open(pl.Charge(SERVER, "other-task", NONCE, pl.run_hash("other-task", NONCE), 1, "x"))
    held: list[int] = []
    with pytest.raises(pl.PlacementError, match=f"{SERVER}: does_not_fit"):
        pl.reserve_slot(world.state, SERVER, 1, TASK, NONCE, lambda: held.append(1))
    assert not held and index.count(SERVER) == 1
    # Covered by the memory reading, it takes no room.
    pl.reserve_slot(world.state, SERVER, 1, TASK, NONCE, lambda: held.append(1), index.names(SERVER))
    assert held == [1] and index.count(SERVER) == 2
    world.index.quarantine(SERVER, "test")
    decision = pl.place(settings, task_class=pl.ClassReserve("review", 1),
                        snapshots=lambda: {"main": _snap("main", weight="normal"), SERVER: _snap(SERVER)},
                        quarantined=world.index.quarantined, now=100.0)
    assert decision.refused[SERVER] == "quarantined"


def test_sol10_3_failed_hold_write_removes_the_charge(world: World) -> None:
    """sol-10.3: a charge written before a hold that then fails must not stay open with no release path."""
    charge = pl.Charge(SERVER, TASK, NONCE, world.h, os.getpid(), "start")

    def hold() -> None:
        raise OSError("disk full")

    with pytest.raises(OSError):
        pl.reserve_charge(world.index, charge, hold)
    assert world.index.entries(SERVER) == []


def _reconcile(world: World, *, record: dict | None, creator_alive: bool = False,
               supervisor_alive: bool = False) -> pl.ReconcileReport:
    return pl.reconcile(world.index, {SERVER: world.hands}, read_record=lambda t, n: record,
                        creator_alive=lambda c: creator_alive, supervisor_alive=lambda r: supervisor_alive,
                        collect=lambda c: True)


def test_sol10_3_crash_after_index_write_is_released_once_creator_is_dead(world: World) -> None:
    """sol-10.3: an index entry with no record and no remote object must be reconciled from the index side."""
    world.hands.runs.clear()
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    assert _reconcile(world, record=None, creator_alive=True).kept == [f"{SERVER}/{TASK}.{NONCE}"]
    assert world.index.entries(SERVER) != []
    report = _reconcile(world, record=None, creator_alive=False)
    assert report.released == [f"{SERVER}/{TASK}.{NONCE}"] and world.index.entries(SERVER) == []
    assert world.hands.lock_violations == []


@pytest.mark.parametrize("leftover", ["run_dir", "fence"])
def test_sol11_4_recordless_charge_with_directory_or_fence_only_is_released(world: World, leftover: str) -> None:
    """sol-11.4: a run directory or a fence alone (no unit) must not strand the charge of a recordless run."""
    run = world.hands.runs[world.h]
    run.run_dir = leftover == "run_dir"
    run.fence = leftover == "fence"
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    report = _reconcile(world, record=None)
    assert report.released and world.index.entries(SERVER) == [] and world.h not in world.hands.runs


def test_sol9_b1_terminal_record_with_live_unit_is_stopped_then_released_not_a_stray(world: World) -> None:
    """sol-9 B1: a unit of a terminal run awaiting cleanup must be stopped and released, never reported a stray."""
    world.provider = pl.FakeProvider(outputs(), linger=True)
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    assert world.run.start(1, "inputs") is not None
    report = _reconcile(world, record={"status": "failed"})
    assert report.released and report.strays == [] and world.index.entries(SERVER) == []
    assert ("stop", world.h, None) in world.hands.audit


def test_sol11_4_charge_deleted_only_after_confirmed_release_and_lost_reply_resumes(world: World) -> None:
    """sol-9 transport / sol-11.4: a lost release reply must keep the charge; the next cycle completes cleanup."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    world.hands.lose_release_reply = True
    first = _reconcile(world, record={"status": "done"})
    assert first.kept and world.index.entries(SERVER) != []
    second = _reconcile(world, record={"status": "done"})
    assert second.released and world.index.entries(SERVER) == []


def test_sol11_4_run_admitted_after_the_scan_is_not_stopped_as_a_stray(world: World) -> None:
    """sol-11.4: a charge created after the index scan must be found by a fresh exact lookup before any stop."""
    index = world.index
    original = index.entries

    def entries_then_admit(server: str, **kwargs) -> list[pl.Charge]:
        scanned = original(server, **kwargs)  # the scan sees nothing; admission lands right after it
        index.open(pl.Charge(SERVER, TASK, NONCE, world.h, os.getpid(), "live"))
        return scanned

    index.entries = entries_then_admit  # type: ignore[method-assign]
    report = _reconcile(world, record=None, creator_alive=True)
    assert report.strays == [] and ("stop", world.h, None) not in world.hands.audit
    assert not index.quarantined(SERVER)


def test_sol10_3_true_stray_is_fenced_and_server_quarantined(world: World) -> None:
    """design v10 §3(e): a remote run with no charge at all must be stopped and the server quarantined."""
    report = _reconcile(world, record=None)
    assert report.strays == [f"{SERVER}/{world.h}"] and world.hands.runs[world.h].fence
    assert world.index.quarantined(SERVER)


def test_sol10_3_unreachable_server_keeps_charge_and_quarantines(world: World) -> None:
    """sol-10.3 / P3: no connection must keep the charge (no release on silence) and quarantine the server."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    world.hands.reachable = False
    report = _reconcile(world, record={"status": "failed"})
    assert report.quarantined == [SERVER] and world.index.entries(SERVER) != []


def test_sol11_4_release_fences_out_delayed_start_and_prepare(world: World) -> None:
    """sol-11.4: a start or prepare delayed past release must be refused, not recreate the run on server 2."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    assert _reconcile(world, record={"status": "failed"}).released
    with pytest.raises(pl.HandsRefused, match="released"):
        world.hands.start(world.h, 1, "digest")
    with pytest.raises(pl.HandsRefused, match="released"):
        world.hands.prepare(world.h, TASK, NONCE, {})
    assert world.h not in world.hands.runs and world.hands.provider_execs == 0


# ----------------------------------------------------------------------------------------- start, cancel


def test_sol10_3_launch_is_durable_at_starting_before_start_is_sent(world: World) -> None:
    """sol-10.3: the launch identity must be on disk before ``start`` leaves main, or a crash loses it."""
    seen: list[dict] = []
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        seen.append(world.run.read()["launches"][str(n)])
        return original(h, n, digest)

    world.hands.start = start  # type: ignore[method-assign]
    assert finish(world) == 0
    assert seen[0]["state"] == "starting" and seen[0]["unit"] == pl.unit_name(world.h, 1)
    assert seen[0]["launch_digest"] == world.record()["launches"]["1"]["launch_digest"]


def test_sol7_2_cancel_before_start_needs_no_pid_and_sends_zero_starts(world: World) -> None:
    """sol-7.2 / R3a: a PID-less run must be cancellable, and a mark before ``starting`` means zero starts."""
    assert world.record().get("pid") is None
    assert world.run.cancel("client-1") == "cancel_marked"
    assert world.run.start(1, "inputs") is None
    assert world.record()["status"] == "cancelled"
    assert world.hands.count("start") == 0 and world.hands.provider_execs == 0


def test_sol9_b2_lost_start_reply_fences_the_pending_unit_and_never_falls_back(world: World) -> None:
    """sol-9 B2 / R3a: a lost reply after systemd accepted the unit must end typed, with the gate refusing."""
    world.hands.lose_start_reply = True
    assert world.run.start(1, "inputs") is None
    record = world.record()
    assert (record["status"], record["error"]) == ("failed", "placement_start_unknown")
    assert world.hands.runs[world.h].units[1].gate == "refused"
    assert world.hands.provider_execs == 0 and world.hands.count("start") == 1
    assert world.hands.lock_violations == []


def test_sol10_1_lost_reply_after_the_provider_ran_never_authorizes_another_run(world: World) -> None:
    """sol-10.1: a start whose provider already ran and was collected must still fail, never re-admit or retry."""
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        original(h, n, digest)  # the unit runs to collection on server 2
        raise pl.HandsReplyLost("start")

    world.hands.start = start  # type: ignore[method-assign]
    assert world.run.start(1, "inputs") is None
    record = world.record()
    assert (record["status"], record["error"]) == ("failed", "placement_start_unknown")
    assert world.hands.count("start") == 1 and world.hands.count("get") == 0
    assert world.run.start(2, "inputs") is None and world.hands.count("start") == 1


def test_sol7_3_restart_with_a_starting_launch_never_resends_start(world: World) -> None:
    """sol-7 proof 3 (power loss): a launch left at ``starting`` must be settled, never started a second time."""
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        original(h, n, digest)
        raise Killed

    world.hands.start = start  # type: ignore[method-assign]
    with pytest.raises(Killed):
        world.run.start(1, "inputs")
    world.hands.start = original  # type: ignore[method-assign]
    restarted = pl.PlacementRun(world.run.path, world.hands, world.settings, clock=world.clock)
    with pytest.raises(pl.PlacementError, match="placement_launch_exists"):
        restarted.start(1, "inputs")
    restarted.recover_starting()
    assert world.hands.count("start") == 1
    assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_start_unknown")


def test_sol9_3_unreachable_start_settles_failed_placement_unreachable_and_quarantines(world: World) -> None:
    """sol-9.3: no connection must settle a supported terminal status with a typed reason and quarantine."""
    world.hands.reachable = False
    assert world.run.start(1, "inputs") is None
    record = world.record()
    assert (record["status"], record["error"]) == ("failed", "placement_unreachable")
    assert record["status"] in pl.TERMINAL and world.index.quarantined(SERVER)


def test_sol7_2_cancel_after_start_stops_by_name_and_imports_nothing(world: World) -> None:
    """sol-7.2 / R3a: cancel after ``started`` must stop the exact unit by name; zero imports, zero messages."""
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None and child.pid is None
    assert world.run.cancel("client-1") == "cancel_marked"  # the mark alone; no signal flag is set
    assert child.wait(timeout=5) == -15
    assert world.run.commit(world.final) == "cancelled"
    assert world.hands.count("get") == 0 and world.fleet.messages == [] and not world.final.exists()
    assert world.hands.lock_violations == []


def test_sol11_2_cancel_during_transfer_leaves_no_result_and_no_message(world: World) -> None:
    """sol-11.2: a cancel that lands while blobs are transferring must leave no installed result or message."""
    original = world.hands.get
    fired: list[bool] = []

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if name == "final" and not fired:
            fired.append(True)
            assert world.run.cancel("client-1") == "cancel_marked"
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    finish(world)
    assert world.run.commit(world.final) == "cancelled"
    assert not world.final.exists() and world.fleet.messages == [] and not world.run.import_root.exists()


def test_sol10_1_durable_mark_after_verification_wins_without_the_signal(world: World) -> None:
    """sol-10.1 / sol-11.2: the locked commit must read the durable mark, not a signal flag that never arrived."""
    finish(world)
    assert world.final.exists() is False  # sol-11.2: verified output stays private until commit
    assert world.run.cancel("client-1") == "cancel_marked"  # mark only; no signal reaches the supervisor
    assert world.run.commit(world.final) == "cancelled"
    assert not world.final.exists() and world.fleet.messages == []
    assert world.record()["final_delivery"] == {"state": "abandoned", "reason": "cancelled"}


def test_r5a_cancel_after_commit_is_too_late(world: World) -> None:
    """R5a: once the commit opened the publication, cancel must answer ``cancel_too_late``, not half-cancel."""
    finish(world)
    assert world.run.commit(world.final) == "done"
    assert world.run.cancel("client-1") == "cancel_too_late"
    assert len(world.fleet.messages) == 1 and world.record()["status"] == "done"


def test_sol11_2_run_without_fleet_request_also_has_a_locked_cutoff(tmp_path: Path, clock: FakeClock,
                                                                   settings: pl.PlacementSettings) -> None:
    """sol-11.2: a run with no Fleet request must still promote only through the locked commit."""
    files = outputs()
    del files[pl.DELIVERY_BLOB]
    world = World(tmp_path, clock, settings, pl.FakeProvider(files))
    finish(world)
    assert world.run.cancel("client-1") == "cancel_marked"
    assert world.run.commit(world.final) == "cancelled" and not world.final.exists()


# ------------------------------------------------------------------------------------------ import barrier


def test_sol10_2_wait_raises_until_collected_cgroup_gone_and_seal_present(world: World) -> None:
    """sol-10.2: ``wait`` must not report an exit (opening parse) while the unit runs; no ``get`` meanwhile."""
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=3)
    assert child.poll() is None and world.hands.count("get") == 0


def test_r8a_held_cgroup_blocks_every_get_until_empty(world: World) -> None:
    """R8a: a double-forked child holding the cgroup must keep the barrier shut; no ``get`` until it is empty."""
    world.provider = pl.FakeProvider(outputs(), hold_cgroup=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=3)
    assert world.hands.count("get") == 0
    world.hands.release_cgroup(world.h, 1)
    assert child.wait(timeout=3) == 0


def test_sol11_3_collected_unit_without_seal_is_a_typed_failure(world: World) -> None:
    """sol-11.3: a failed ``ExecStopPost`` (no seal) must end typed, not as an endless wait under deadlines."""
    world.hands.fail_seal = True
    child = world.run.start(1, "inputs")
    assert child is not None
    with pytest.raises(pl.PlacementImportRefused, match="seal_missing"):
        child.wait(timeout=3)
    assert world.hands.count("get") == 0


def test_sol11_3_started_launch_unknown_to_the_server_is_a_typed_failure(world: World) -> None:
    """sol-11.3 (same class as the missing seal): a launch the server lost must end typed, not wait forever."""
    child = world.run.start(1, "inputs")
    assert child is not None
    del world.hands.runs[world.h].units[1]
    with pytest.raises(pl.PlacementImportRefused, match="launch_missing"):
        child.wait(timeout=3)


def test_sol11_3_slow_transfer_after_exit_has_its_own_budget(world: World, clock: FakeClock) -> None:
    """sol-11.3: a slow ``get`` after the unit exited must not spend the provider's wait budget (own deadline)."""
    world.hands.get_delay_s = 2.0  # each chunk takes longer than the whole wait timeout below
    child = world.run.start(1, "inputs")
    assert child is not None
    assert child.wait(timeout=1) == 0
    assert clock.t - 1000.0 > 1


def test_sol11_3_transfer_past_the_import_budget_is_a_typed_failure(world: World) -> None:
    """sol-11.3: a transfer that never finishes must stop at the import budget with a typed failure."""
    world.hands.get_delay_s = 100.0
    child = world.run.start(1, "inputs")
    assert child is not None
    with pytest.raises(pl.PlacementImportRefused, match="import_deadline"):
        child.wait(timeout=1)


def test_sol10_2_linger_stop_imports_through_the_same_verified_path(world: World) -> None:
    """sol-10.2 / sol-11.3: ending a lingering provider must stop by name and import only verified files."""
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    child.end_lingering()
    assert ("stop", world.h, None) in world.hands.audit and not world.hands.runs[world.h].fence
    assert child.wait(timeout=3) == 0
    assert world.record()["launches"]["1"]["state"] == "imported"


def test_sol10_2_linger_with_a_bad_receipt_is_refused(tmp_path: Path, clock: FakeClock,
                                                     settings: pl.PlacementSettings) -> None:
    """sol-10.2: the linger path must not skip receipt verification (another launch's receipt is refused)."""
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(receipt=receipt(2)), linger=True))
    child = world.run.start(1, "inputs")
    assert child is not None
    child.end_lingering()
    with pytest.raises(pl.PlacementImportRefused, match="another launch"):
        child.wait(timeout=3)


def test_sol10_2_terminate_is_a_fenced_stop_by_name_never_a_local_pid(world: World) -> None:
    """sol-10.2: placed ``terminate`` must fence and stop the unit on server 2 and import nothing."""
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None and child.pid is None
    child.terminate()
    assert world.hands.runs[world.h].fence and child.wait(timeout=3) == -15
    assert world.hands.count("get") == 0


_REFUSED_RECEIPT = receipt(1).replace(b'"status": "ran"', b'"status": "refused", '
                                     b'"reason": "the canary failed: write_open .agent/x gave ENOENT\\n"')


@pytest.mark.parametrize(("files", "match", "error"), [
    (outputs(receipt=receipt(0)), "another launch", "placement_import_refused:receipt"),
    (outputs(receipt=receipt(1, task="other-task")), "another run", "placement_import_refused:receipt"),
    # r2 F6: refused before verify
    (outputs(receipt=b'{"schema": 1'), "placement_import_refused:receipt$", "placement_import_refused:receipt"),
    # Right run, mode and launch, so only the broker's verifier can refuse it: its refusal must end the import.
    (outputs(receipt=receipt(1).replace(b'"passed": true', b'"passed": false')), "write_boundary_refused",
     "placement_import_refused:receipt: write_boundary_refused: ran"),
    (outputs(receipt=_REFUSED_RECEIPT), "write_boundary_refused",
     "placement_import_refused:receipt: write_boundary_refused: the canary failed: write_open .agent/x gave ENOENT?"),
    # No boundary ran: the peer's exec failed first and sealed only its stderr line.
    ({"stderr": b"warning\nhands_serve: exec_failed: ValueError code=review_output_schema_unavailable\n"},
     "no receipt", "placement_import_refused:seal_invalid: no receipt; "
                   "hands_serve: exec_failed: ValueError code=review_output_schema_unavailable"),
    ({}, "seal_invalid", "placement_import_refused:seal_invalid"),
])
def test_r8a_receipt_of_another_launch_or_task_is_refused_before_parse(
        tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings, files: dict, match: str,
        error: str) -> None:
    """sol-9 transport / R8a: a receipt of launch n−1, another task or a truncated one must refuse the import.

    Defect class (#2325): a placed failure's cause is dropped from the record. The boundary's own refusal read only
    ``placement_import_refused:receipt``, and an exec that failed before the boundary read only ``seal_invalid``
    (its line was in the peer's journal). A local run records the verifier's refusal; a placed one records it,
    and the last line of a sealed stderr when no receipt exists, as printable text."""
    world = World(tmp_path, clock, settings, pl.FakeProvider(files))
    with pytest.raises(pl.PlacementImportRefused, match=match):
        finish(world)
    record = world.record()
    assert record["launches"]["1"]["state"] == "started"
    assert (record["status"], record["error"]) == ("failed", error)
    assert world.run.commit(world.final) == "failed"  # no promotion path exists for an unimported launch
    assert not world.final.exists() and world.fleet.messages == []


def test_r8a_seal_of_another_launch_is_refused(world: World) -> None:
    """sol-9 transport: a seal whose launch digest or InvocationID differs from the record must be refused."""
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        data = original(h, n, name, offset, limit, timeout=timeout)
        return data.replace(b'"invocation_id": "', b'"invocation_id":"x') if name == "seal" else data

    world.hands.get = get  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementImportRefused, match="seal_invocation_mismatch"):
        finish(world)


def test_r8a_tampered_blob_is_refused_by_its_sealed_digest(world: World) -> None:
    """R8a: a blob whose bytes differ from its sealed SHA-256 must refuse the import."""
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        data = original(h, n, name, offset, limit, timeout=timeout)
        return data.replace(b"APPROVE", b"REJECTS") if name == "final" else data

    world.hands.get = get  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementImportRefused, match="digest_mismatch"):
        finish(world)


def test_sol7_6_interrupted_get_resumes_and_a_multi_frame_result_succeeds(world: World) -> None:
    """sol-7 proof 6 / R8a: a result larger than one frame, cut mid-transfer, must resume and pass."""
    world.hands.interrupt_get_after = 200
    assert finish(world) == 0
    staged = world.run.import_root / "1"
    assert (staged / "stdout").read_bytes() == b"provider stdout\n" * 20
    assert not list(staged.glob("*.part"))


def test_r8a_get_cut_by_a_supervisor_restart_resumes_from_the_part_file(world: World) -> None:
    """R8a: after a restart mid-blob, the import must resume at the bytes already on disk, not start over."""
    original = world.hands.get
    seen: list[tuple[str, int]] = []

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        seen.append((name, offset))
        if (name, offset) == ("stdout", 128) and seen.count(("stdout", 128)) == 1:
            raise Killed
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    child = world.run.start(1, "inputs")
    assert child is not None
    with pytest.raises(Killed):
        child.wait(timeout=3)
    restarted = pl.PlacementRun(world.run.path, world.hands, world.settings, clock=world.clock)
    assert pl.RemoteChild(restarted, 1).wait(timeout=3) == 0
    after = [offset for name, offset in seen[seen.index(("stdout", 128)) + 1:] if name == "stdout"]
    assert after[0] == 128
    assert (world.run.import_root / "1" / "stdout").read_bytes() == b"provider stdout\n" * 20


@pytest.mark.parametrize(("files", "match"), [
    (outputs(**{f"result-{i}": b"r" * 90 for i in range(4)}), "import_budget"),
    # A seal without a receipt: its diagnostic stderr is fetched only within the same budget (PR 2370 F1).
    ({"stderr": b"hands_serve: exec_failed: ValueError\n" * 20}, "seal_invalid$"),
])
def test_sol11_5_aggregate_over_main_import_budget_is_refused_before_any_blob_write(
        tmp_path: Path, clock: FakeClock, files: dict, match: str) -> None:
    """sol-11.5: individually valid files over main's aggregate budget must be refused before the first byte."""
    tight = pl.PlacementSettings(enabled=True, chunk_bytes=64, import_free_floor_bytes=1,
                                 import_budget_bytes=400, parser_input_bytes=1000)
    world = World(tmp_path, clock, tight, pl.FakeProvider(files))
    with pytest.raises(pl.PlacementImportRefused, match=match):
        finish(world)
    written = [path for path in world.run.import_root.rglob("*") if path.is_file()]
    assert written == []  # not one blob byte reached main's disk


def test_sol11_5_parser_input_over_its_limit_is_refused(tmp_path: Path, clock: FakeClock) -> None:
    """sol-11.5: stdout, stderr or the final file beyond the parser limit must be refused before transfer."""
    tight = pl.PlacementSettings(enabled=True, import_free_floor_bytes=1, parser_input_bytes=10)
    world = World(tmp_path, clock, tight)
    with pytest.raises(pl.PlacementImportRefused, match="parser_input_too_large"):
        finish(world)


# -------------------------------------------------------------------------------------------- upload


def test_sol11_5_upload_aggregate_over_budget_is_refused_before_the_first_byte(world: World) -> None:
    """sol-10.5 / sol-11.5: the run's input total must be checked before any ``put`` writes a byte."""
    tight = pl.PlacementSettings(enabled=True, upload_budget_bytes=100)
    with pytest.raises(pl.PlacementError, match="placement_upload_refused:budget"):
        pl.upload(world.hands, world.h, {"prompt": b"p" * 60, "schema": b"s" * 60}, tight, cancelled=world.run.cancel_marked)
    assert world.hands.count("put") == 0


def test_r8a_interrupted_put_resumes_and_succeeds(world: World) -> None:
    """R8a: a ``put`` whose reply is lost mid-blob must resume at the server's offset and complete."""
    world.hands.interrupt_put_after = 10
    pl.upload(world.hands, world.h, {"prompt": b"0123456789abcdefghij"},
              pl.PlacementSettings(enabled=True, chunk_bytes=7), cancelled=world.run.cancel_marked)
    assert bytes(world.hands.runs[world.h].puts["prompt"][2]) == b"0123456789abcdefghij"


def test_r8a_server_quota_counts_partial_uploads(world: World, settings: pl.PlacementSettings) -> None:
    """sol-11.5: the server's reservation must include partial uploads, refused before the blob's first byte."""
    world.hands.put_quota_bytes = 30
    world.hands.runs[world.h].puts["first"] = ("0" * 64, 20, bytearray(b"half"))
    with pytest.raises(pl.PlacementError, match="placement_upload_refused:quota"):
        pl.upload(world.hands, world.h, {"second": b"x" * 20}, settings, cancelled=world.run.cancel_marked)
    assert "second" not in world.hands.runs[world.h].puts


# ------------------------------------------------------------------------------------------- prepare


@pytest.mark.parametrize(("change", "field"), [
    ({"linked_worktree": False}, "linked_worktree"),
    ({"branch": ""}, "branch"),
    ({"origin_url": "/srv/cache/repo.git"}, "origin_url"),
    ({"head": "f" * 40}, "head"),
])
def test_sol11_1_clone_style_checkout_is_refused_before_start(tmp_path: Path, clock: FakeClock,
                                                             settings: pl.PlacementSettings, change: dict,
                                                             field: str) -> None:
    """sol-11.1 / r1 F11: a clone, detached HEAD or cache origin the boundary would refuse must end the run at
    prepare, through the normal workflow, with zero starts."""
    world = World(tmp_path, clock, settings, prepare=False)
    with pytest.raises(pl.PlacementError, match="placement_not_prepared"):
        world.run.start(1, "inputs")  # no start without an accepted checkout
    world.hands.prepare_report = change
    assert world.run.prepare(SPEC) is False
    record = world.record()
    assert (record["status"], record["error"]) == ("failed", f"placement_prepare_mismatch:{field}")
    assert world.run.start(1, "inputs") is None
    assert world.hands.count("start") == 0 and world.hands.provider_execs == 0


def test_sol11_1_matching_checkout_report_allows_the_start(tmp_path: Path, clock: FakeClock,
                                                          settings: pl.PlacementSettings) -> None:
    """sol-11.1 positive control: the same workflow with a matching report must reach exactly one start."""
    world = World(tmp_path, clock, settings, prepare=False)
    assert world.run.prepare(SPEC) is True
    assert finish(world) == 0 and world.hands.count("start") == 1


# ---------------------------------------------------------------------------------------------- Fleet


def test_r5_one_publication_from_main_after_import(world: World) -> None:
    """R5 / design §3(d): exactly one message, published by main under the run key, after the verified import."""
    finish(world)
    assert world.fleet.messages == []
    assert world.run.commit(world.final) == "done"
    assert world.fleet.messages == [(KEY, "cto", "review verdict")]
    assert world.final.read_bytes() == b'{"verdict": "APPROVE"}'
    delivered = world.record()["final_delivery"]
    assert (delivered["state"], delivered["message_id"]) == ("published", "msg-1")
    assert world.run.commit(world.final) == "done" and len(world.fleet.messages) == 1
    assert world.record()["final_delivery"] == delivered  # a settled run's publication is never reopened


def test_r5a_kill_before_publishing_abandons_with_zero_messages(world: World) -> None:
    """R5a: a supervisor killed before the commit must leave ``abandoned`` and never publish."""
    finish(world)
    assert world.run.recover_after_supervisor_death() == "crashed"
    assert world.record()["final_delivery"] == {"state": "abandoned", "reason": "crashed"}
    assert world.run.commit(world.final) == "crashed" and world.fleet.messages == []


@pytest.mark.parametrize(("mode", "messages"), [("kill_before_commit", 0), ("kill_after_commit", 1)])
def test_sol10_4_kill_inside_publication_is_unknown_and_never_resent(world: World, mode: str,
                                                                    messages: int) -> None:
    """sol-10.4 / R5a: death inside the publish transaction must settle ``unknown`` with no automatic resend."""
    world.fleet.mode = mode
    finish(world)
    with pytest.raises(Killed):
        world.run.commit(world.final)
    assert world.run.recover_after_supervisor_death() == "crashed"
    delivered = world.record()["final_delivery"]
    assert (delivered["state"], delivered["reason"]) == ("unknown", "crashed")
    world.fleet.mode = "ok"
    assert world.run.commit(world.final) == "crashed"
    assert len(world.fleet.messages) == messages


def test_sol10_4_past_publish_by_is_abandoned_expired_and_never_published_later(world: World,
                                                                               clock: FakeClock) -> None:
    """sol-10.4 / R5a: a request past ``publish_by`` must be ``abandoned:expired``; still zero messages later."""
    finish(world)
    clock.t += 3600 + world.settings.import_seconds + 1
    assert world.run.commit(world.final) == "timeout"
    assert world.record()["final_delivery"] == {"state": "abandoned", "reason": "expired"}
    clock.t += 3600
    assert world.run.commit(world.final) == "timeout"
    assert world.fleet.messages == [] and not world.final.exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory-link", "missing"])
def test_worker_cannot_export_foreign_or_special_artifacts(tmp_path: Path, kind: str) -> None:
    """A placed task cannot cause the peer to read a host file or block on a FIFO during export."""
    root = tmp_path / "report.artifacts"
    if kind != "missing":
        root.mkdir()
        target = tmp_path / "outside"
        target.write_bytes(b"private")
        name = root / "report"
        if kind == "symlink":
            name.symlink_to(target)
        elif kind == "hardlink":
            name.hardlink_to(target)
        elif kind == "directory-link":
            name.symlink_to(tmp_path, target_is_directory=True)
        else:
            os.mkfifo(name)
    with pytest.raises(pl.PlacementError, match="placement_artifacts_invalid"):
        pl.export_artifacts(root, tmp_path)
    assert not list(tmp_path.glob("artifact-*"))


def _manifest(*paths: str) -> bytes:
    return json.dumps([{"path": path, "size": 5, "sha256": hashlib.sha256(b"proof").hexdigest()}
                       for path in paths]).encode()


@pytest.mark.parametrize("quiet", [False, True])
def test_large_read_only_artifact_tree_survives_seal_and_quiet_collection(tmp_path, clock, quiet):
    """Input staging counts, result counts and the 1 MiB control limit lost valid review evidence."""
    world = World(tmp_path, clock, pl.PlacementSettings(enabled=True))
    source = tmp_path / "peer" / "report.artifacts"
    # A shared prefix that expands when JSON-escaped, plus more than 256 distinct directories.
    prefix = ('"' * 230 + "/") * 8
    expected = {f"{prefix}{i}/proof": str(i).encode() for i in range(300)}
    for path, data in expected.items():
        (source / path).parent.mkdir(parents=True)
        (source / path).write_bytes(data)
    if quiet:
        assert finish(world) == 0  # No artifacts in the seal. The peer exports on the first quiet get.
    pl.export_artifacts(source, tmp_path, collect=quiet)
    world.provider.files.update({p.name: p.read_bytes() for p in tmp_path.glob("artifact-*")})
    root = world.state / f"{TASK}.artifacts"
    if quiet:
        summary = world.run.collect_artifacts()
        assert summary["state"] == "promoted", summary
        root = world.state / summary["path"]
    else:
        assert finish(world) == 0
        assert world.run.commit(world.final) == "done"
        assert world.final.read_bytes() == world.provider.files["final"]
        assert not root.exists()
        assert world.run.collect_artifacts()["state"] == "promoted"
    assert {path: (root / path).read_bytes() for path in expected} == expected


def test_artifact_capacity_does_not_expand_input_staging(launch, tmp_path):
    spec, record = launch
    root = spec.prompt_file.with_suffix(".inputs")
    root.mkdir()
    for i in range(129):
        (root / str(i)).touch()
    with pytest.raises(pl.PlacementError, match="file count"):
        pl.launch_blobs(spec, record)
    pl.export_artifacts(root, tmp_path)
    assert len(json.loads((tmp_path / pl.ARTIFACT_MANIFEST).read_bytes())) == 129


def test_quiet_collection_bounds_omissions_independently_of_inputs(tmp_path):
    root = tmp_path / "report.artifacts"
    root.mkdir()
    for i in range(385):
        (root / f"bad:{i}").touch()
    pl.export_artifacts(root, tmp_path, collect=True)
    rows, omitted = pl._collection_manifest((tmp_path / pl.ARTIFACT_MANIFEST).read_bytes())
    assert not rows and len(omitted["unsafe_name"]) == 385


@pytest.mark.parametrize("case", ["digest", "size", "budget", "count", "before-import", "before-promotion"])
def test_artifact_integrity_and_disk_limits_fail_closed(world: World, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An oversized, altered or unsafe-to-promote response must never be reported as delivered."""
    from types import SimpleNamespace

    manifest = _manifest("result")
    if case == "digest":
        manifest = manifest.replace(hashlib.sha256(b"proof").hexdigest().encode(), b"a" * 64)
    elif case == "size":
        manifest = manifest.replace(b'"size": 5', b'"size": 4')
    elif case == "budget":
        world.run.settings = pl.PlacementSettings(enabled=True, import_budget_bytes=10)
    elif case == "count":
        # A peer can forge a manifest just beyond the export cap but inside the seal's result allowance.
        world.run.settings = pl.PlacementSettings(enabled=True)
        manifest = _manifest(*(str(i) for i in range(2049)))
        world.provider.files.update({f"artifact-{i}": b"proof" for i in range(2049)})
    world.provider.files.update({pl.ARTIFACT_MANIFEST: manifest, "artifact-0": b"proof"})

    def disk(_path):
        return SimpleNamespace(total=10000, used=9000, free=1000)

    if case in {"before-promotion", "before-import"}:
        if case == "before-import":
            monkeypatch.setattr(pl.shutil, "disk_usage", disk)
        assert finish(world) == 0
        monkeypatch.setattr(pl.shutil, "disk_usage", disk)
        assert world.run.commit(world.final) == "done"
        assert world.run.collect_artifacts()["error"] == "placement_import_refused:import_disk_floor"
        assert world.final.exists() and not (world.state / f"{TASK}.artifacts").exists()
        return
    else:
        reason = {"budget": "import_budget"}.get(case, "artifacts_invalid")
        with pytest.raises(pl.PlacementImportRefused, match=reason):
            finish(world)
    assert not (world.state / f"{TASK}.artifacts").exists() and not world.fleet.messages


@pytest.mark.parametrize("paths", [["../escape"], ["/absolute"], ["x", "x"], ["x", "x/y"], ["missing"],
                                   ["a\nb"], ["a\u202eb"], None])
def test_remote_artifact_manifest_cannot_escape_or_drop_blobs(world: World, paths: list[str] | None) -> None:
    """A forged seal cannot select a destination outside the task, collide, or hide missing bytes."""
    if paths is not None:
        world.provider.files[pl.ARTIFACT_MANIFEST] = _manifest(*paths)
    if paths != ["missing"]:
        for i in range(len(paths or ["orphan"])):
            world.provider.files[f"artifact-{i}"] = b"proof"
    with pytest.raises(pl.PlacementImportRefused, match="artifacts_invalid"):
        finish(world)
    assert not (world.state / f"{TASK}.artifacts").exists() and not world.fleet.messages


@pytest.mark.parametrize("case", ["changed", "foreign", "cancel", "publish-failed", "before-rename", "after-rename"])
def test_artifacts_belong_only_to_the_verified_commit(world: World, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Placement-dependent artifact loss or premature exposure across a cancellation or crash."""
    world.provider.files.update({pl.ARTIFACT_MANIFEST: _manifest("nested/result"), "artifact-0": b"proof"})
    assert finish(world) == 0
    root = world.state / f"{TASK}.artifacts"
    assert not root.exists()
    assert not (world.run.import_root / "1" / "artifact-0").exists()
    if case in {"changed", "foreign"}:
        assert world.run.commit(world.final) == "done"
        if case == "changed":
            world.provider.files["artifact-0"] = b"other"
        else:
            root.symlink_to(world.state, target_is_directory=True)
        assert world.run.collect_artifacts()["state"] == "kept"
        assert world.final.exists() and not (root / "nested").exists()
        return
    elif case == "cancel":
        assert world.run.cancel("client-1") == "cancel_marked"
        assert world.run.commit(world.final) == "cancelled" and not root.exists()
    elif case == "publish-failed":
        world.fleet.mode = "refuse"
        assert world.run.commit(world.final) == "failed"
        assert world.run.collect_artifacts()["state"] == "promoted"
        assert (root / "nested/result").read_bytes() == b"proof"
    else:
        assert world.run.commit(world.final) == "done"
        rename = pl.os.rename

        def crash(src, dest, **kwargs):
            if Path(dest) != root:
                return rename(src, dest, **kwargs)
            if case == "after-rename":
                rename(src, dest, **kwargs)
            raise Killed

        with monkeypatch.context() as scoped:
            scoped.setattr(pl.os, "rename", crash)
            with pytest.raises(Killed):
                world.run.collect_artifacts()
        assert root.exists() == (case == "after-rename")
        assert world.run.collect_artifacts()["state"] == "promoted"
        assert (root / "nested/result").read_bytes() == b"proof"
        assert len(world.fleet.messages) == 1
        return
    assert not world.fleet.messages


@pytest.mark.parametrize("case", ["digest", "disk", "escape", "negative", "hash", "unanswered"])
def test_a_failed_artifact_copy_never_counts_as_done(world: World, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#3362): the server deletes the only copy although main has none, or has other bytes. A definite
    failure is recorded as ``kept``; an unanswered call records nothing, so the next pass copies the files."""
    from types import SimpleNamespace

    world.provider.files.update({pl.ARTIFACT_MANIFEST: _manifest("../out" if case == "escape" else "handoff.md"),
                                 "artifact-0": b"other" if case == "digest" else b"proof"})
    if case in {"negative", "hash"}:  # a negative size would cancel another file's size out of the import budget
        rows = json.loads(_manifest("handoff.md", "other"))
        rows[1].update({"size": -5} if case == "negative" else {"sha256": "no digest"})
        world.provider.files.update({pl.ARTIFACT_MANIFEST: json.dumps(rows).encode(), "artifact-1": b"proof"})
    child = world.run.start(1, "inputs")
    assert child is not None and world.run.cancel("client-1") == "cancel_marked"  # over, and nothing was imported
    with monkeypatch.context() as fault:
        if case == "disk":
            fault.setattr(pl.shutil, "disk_usage", lambda _path: SimpleNamespace(total=10000, used=9000, free=1000))
        if case == "unanswered":
            world.hands.interrupt_get_after = 0
            with pytest.raises(pl.HandsReplyLost):
                world.run.collect_artifacts()
            assert "artifacts" not in world.record()
        outcome = world.run.collect_artifacts()
    copied = world.state / f"{TASK}.artifacts" / f"placed-{NONCE}" / "handoff.md"
    if case == "unanswered":
        assert outcome["state"] == "promoted" and copied.read_bytes() == b"proof"
    else:
        reason = {"digest": "digest_mismatch", "disk": "import_disk_floor"}.get(case, "artifacts_invalid")
        assert (outcome["state"], outcome["error"]) == ("kept", f"placement_import_refused:{reason}")
        assert not copied.exists() and not (world.state / "out").exists()
    assert world.run.collect_artifacts() == outcome == world.record()["artifacts"]  # decided once
    assert not list(world.state.glob("*.collect")) and not world.hands.lock_violations


@pytest.mark.parametrize("omitted", [{}, {"private-name": ["a" * 64]}, {"symlink": ["private-name"]},
                                     {"symlink": []}, {"symlink": ["a" * 64] * 3073}])
def test_untrusted_omissions_cannot_supply_alert_text_or_hide_an_empty_manifest(world: World, omitted) -> None:
    """#3362: only fixed rule names and bounded path digests may enter the record or alert."""
    world.run.settings = replace(world.settings, chunk_bytes=256 * 1024)
    world.provider.files[pl.ARTIFACT_MANIFEST] = json.dumps({"files": [], "omitted": omitted}).encode()
    assert world.run.start(1, "inputs") is not None
    assert world.run.cancel("client-1") == "cancel_marked"
    outcome = world.run.collect_artifacts()
    assert outcome["state"] == "kept" and outcome["error"] == "placement_import_refused:artifact_omissions_invalid"
    assert "private-name" not in json.dumps(outcome)


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_retry_after_install_keeps_peer_and_alerts_for_damaged_handoff(
    world: World, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    """A nonempty directory left before the receipt was recorded need not contain the verified handoff."""
    from lu_machinery.dispatcher import change_audit, worker

    world.provider.files.update({pl.ARTIFACT_MANIFEST: _manifest("notes", "nested/handoff.md"),
                                 "artifact-0": b"proof", "artifact-1": b"proof"})
    assert world.run.start(1, "inputs") is not None
    assert world.run.cancel("client-1") == "cancel_marked"
    collect = world.run._collect

    def interrupt_after_install(*args):
        assert collect(*args)["state"] == "promoted"
        raise Killed

    with monkeypatch.context() as interrupted:
        interrupted.setattr(world.run, "_collect", interrupt_after_install)
        with pytest.raises(Killed):
            world.run.collect_artifacts()
    assert "artifacts" not in world.record()
    installed = world.state / f"{TASK}.artifacts" / f"placed-{NONCE}"
    handoff = installed / "nested/handoff.md"
    if damage == "missing":
        handoff.unlink()
    else:
        handoff.write_bytes(b"wrong")  # same size

    notices = []
    monkeypatch.setattr(change_audit, "_alert", lambda key, message: notices.append(message))
    assert worker._collect_placed_artifacts(world.run) is False
    outcome = world.record()["artifacts"]
    assert outcome["state"] == "kept" and (installed / "notes").read_bytes() == b"proof"
    assert len(notices) == 1 and TASK in notices[0] and outcome["error"] in notices[0]


def test_an_unsent_alert_keeps_the_run_charged_until_it_is_sent(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#3362): the server sets a failed copy aside and nobody ever hears of it."""
    from lu_machinery.dispatcher import change_audit, worker

    world.provider.files.update({pl.ARTIFACT_MANIFEST: _manifest("handoff.md"), "artifact-0": b"other"})
    assert world.run.start(1, "inputs") is not None and world.run.cancel("client-1") == "cancel_marked"
    sent: list[str] = []

    def alert(key: str, _message: str) -> None:
        if not sent:
            sent.append("refused")
            raise RuntimeError("authority unavailable")
        sent.append(key)

    monkeypatch.setattr(change_audit, "_alert", alert)
    with pytest.raises(RuntimeError):
        worker._collect_placed_artifacts(world.run)
    assert worker._collect_placed_artifacts(world.run) is False and len(sent) == 2


def test_sol9_b4_delivery_for_another_run_key_is_refused(tmp_path: Path, clock: FakeClock,
                                                         settings: pl.PlacementSettings) -> None:
    """sol-9 B4: a deferred request naming another run's key must not be published under this run."""
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(**{
        pl.DELIVERY_BLOB: delivery(key=f"dispatch-final:other-task:{NONCE}")})))
    with pytest.raises(pl.PlacementImportRefused, match="delivery_invalid"):
        finish(world)
    assert world.record()["error"] == "placement_import_refused:delivery_invalid"
    assert world.run.commit(world.final) == "failed" and world.fleet.messages == []


def test_sol9_b4_definitive_refusal_is_a_typed_failure(world: World) -> None:
    """sol-9 B4: Fleet's definitive refusal must settle ``failed`` with its code, never retried."""
    world.fleet.mode = "refuse"
    finish(world)
    assert world.run.commit(world.final) == "failed"
    record = world.record()
    assert record["error"] == "placement_publish_refused:recipient_unknown"
    assert record["final_delivery"]["state"] == "refused"


# ------------------------------------------------------------------------------------------ durability


def test_sol9_b2_record_and_charge_writes_sync_the_parent_directory(world: World,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """sol-9 B2 / sol-7.1: a rename without a directory fsync can vanish on power loss."""
    synced: list[Path] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    assert world.run.cancel("client-1") == "cancel_marked"
    assert not world.index.root.exists()
    world.index.open(pl.Charge(SERVER, "other-task", NONCE, "h", 1, "x"))
    # r1 F12: the new index directories are reachable after a crash: each new entry's parent is synced too.
    assert {world.state, world.index.root, world.index.root / SERVER} <= set(synced)


# ------------------------------------------------------------------------------- review round 1 (Sol, r1)


@pytest.mark.parametrize(("change", "task_record"), [
    ({"recipient": "someone-else"}, None),
    ({"channel": "Bad Channel"}, None),
    ({"body": "   "}, None),
    ({"extra": "field"}, None),
    ({}, {}),  # the task record binds no recipient, so the run has no delivery target at all
])
def test_r1_f1_deferred_delivery_outside_mains_binding_is_refused(
        tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings, change: dict,
        task_record: dict | None) -> None:
    """r1 F1: the remote host must not choose the recipient, channel or body rules of the run's one publication."""
    doc = {**json.loads(delivery()), **change}
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(**{pl.DELIVERY_BLOB: json.dumps(doc).encode()})),
                  task_record=task_record)
    with pytest.raises(pl.PlacementImportRefused, match="delivery_invalid"):
        finish(world)
    assert world.run.commit(world.final) == "failed"
    assert world.fleet.messages == [] and not world.final.exists()


def test_r1_f2_commit_claim_is_durable_before_the_result_is_visible(world: World,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """r1 F2: a crash right after the result became visible must find the commit claimed, so a later cancel is
    too late and recovery finishes the promotion instead of leaving an installed result behind a cancel."""
    real = pl._install
    installs: list[Path] = []

    def install_then_die(source: Path, dest: Path, root: Path) -> None:
        real(source, dest, root)
        raise Killed

    def counted(source: Path, dest: Path, root: Path) -> None:
        installs.append(dest)
        real(source, dest, root)

    finish(world)
    monkeypatch.setattr(pl, "_install", install_then_die)
    with pytest.raises(Killed):
        world.run.commit(world.final)
    monkeypatch.setattr(pl, "_install", counted)
    record = world.record()
    assert record["committed"] is True and record["result"]["state"] == "promoting"
    visible = world.final.stat().st_ino
    assert world.run.cancel("client-1") == "cancel_too_late"
    synced: list[Path] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    assert world.run.recover_after_supervisor_death() == "crashed"
    # r3 F2: the crash may have come before the rename's directory sync; recovery makes the entry durable.
    assert world.final.parent in synced
    record = world.record()
    assert record["result"]["state"] == "promoted" and world.final.exists()
    assert record["final_delivery"]["state"] == "unknown" and world.fleet.messages == []
    # r2 F2: the crash came after the rename, so the visible result is final: recovery never replaces it.
    assert installs == [] and world.final.stat().st_ino == visible


def test_r2_f2_recovery_installs_a_claimed_result_the_crash_left_unrenamed(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """r2 F2: a crash after the claim and before the rename leaves no result; recovery installs it exactly once."""

    real = pl._install

    def die(source: Path, dest: Path, root: Path) -> None:
        raise Killed

    finish(world)
    monkeypatch.setattr(pl, "_install", die)
    with pytest.raises(Killed):
        world.run.commit(world.final)
    monkeypatch.setattr(pl, "_install", real)
    assert not world.final.exists()
    assert world.run.recover_after_supervisor_death() == "crashed"
    assert world.record()["result"]["state"] == "promoted"
    assert world.final.read_bytes() == outputs()["final"]


def test_r1_f2_reentrant_commit_during_publication_never_publishes_twice(world: World) -> None:
    """r1 F2: a second commit while the first is publishing must observe the claim, not promote or publish."""
    inner: list[str] = []
    original = world.fleet.publish

    def publish(key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        inner.append(world.run.commit(world.final))
        return original(key, channel, sender, recipient, body)

    world.fleet.publish = publish  # type: ignore[method-assign]
    finish(world)
    assert world.run.commit(world.final) == "done"
    assert inner == ["running"] and len(world.fleet.messages) == 1


def test_r1_f3_cancel_while_start_is_in_flight_settles_cancelled(world: World) -> None:
    """r1 F3: a cancel that fences a start in flight must settle ``cancelled``, not ``failed``."""
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        assert world.run.cancel("client-1") == "cancel_marked"
        return original(h, n, digest)

    world.hands.start = start  # type: ignore[method-assign]
    assert world.run.start(1, "inputs") is None
    assert (world.record()["status"], world.record()["error"]) == ("cancelled", None)
    assert world.hands.provider_execs == 0


def test_r1_f3_cancel_after_collection_skips_the_import_without_a_signal(world: World) -> None:
    """r1 F3: a durable mark that lands after the unit was collected must stop the import; no signal is sent."""
    child = world.run.start(1, "inputs")
    assert child is not None
    assert world.run.cancel("client-1") == "cancel_marked"
    assert child.stopped is False and child.wait(timeout=3) == -15
    assert world.hands.count("get") == 0 and world.record()["launches"]["1"]["state"] == "started"
    assert world.run.commit(world.final) == "cancelled" and not world.final.exists()


def test_r1_f4_a_correction_launch_never_promotes_the_previous_import(world: World) -> None:
    """r1 F4: once launch 2 starts, commit must bind to launch 2; launch 1's import is never promoted."""
    assert finish(world) == 0
    world.provider = pl.FakeProvider(outputs(2), linger=True)
    assert world.run.start(2, "inputs") is not None
    assert world.run.commit(world.final) == "failed"
    assert world.record()["error"] == "placement_not_imported"
    assert not world.final.exists() and world.fleet.messages == []


def test_r1_f4_a_verified_import_is_immutable_and_rechecked_at_commit(world: World) -> None:
    """r1 F4: bytes changed after verification must not be promoted, and an imported launch is never refetched."""
    assert finish(world) == 0
    gets = world.hands.count("get")
    restarted = pl.PlacementRun(world.run.path, world.hands, world.settings, clock=world.clock,
                                publisher=world.fleet)
    assert pl.RemoteChild(restarted, 1).wait(timeout=3) == 0 and world.hands.count("get") == gets
    (world.run.import_root / "1" / "final").write_bytes(b'{"verdict": "REJECT!"}')
    assert world.run.commit(world.final) == "failed"
    assert world.record()["error"] == "placement_import_changed"
    assert not world.final.exists() and world.fleet.messages == []


def test_r1_f5_inventory_without_a_provable_identity_is_never_stopped(world: World) -> None:
    """r1 F5: a remote row whose task and nonce do not hash to its name must be reported, never stopped."""
    world.hands.runs[world.h].task_id = "someone-else"
    report = _reconcile(world, record=None)
    # r3 F5: one row that proves no identity makes the whole reply unusable, so nothing acts on any of it.
    assert report.unknown == [f"{SERVER}/list"] and report.strays == []
    assert ("stop", world.h, None) not in world.hands.audit
    assert world.index.quarantine_reason(SERVER) == "inventory_invalid"


def _deep(depth: int) -> bytes:
    return b"[" * depth + b"]" * depth


@pytest.mark.parametrize(("fault", "error"), [
    ("seal", "placement_import_refused:seal_invalid"),
    ("receipt", "placement_import_refused:receipt"),
    ("delivery", "placement_import_refused:delivery_invalid"),
    ("check", "placement_import_refused:check_invalid"),
])
def test_r1_f6_malformed_remote_replies_are_typed_settled_failures(world: World, fault: str, error: str) -> None:
    """r1 F6: over-deep JSON, bad encoding or a malformed check reply must end typed and settle the record."""
    if fault == "receipt":
        world.provider = pl.FakeProvider(outputs(receipt=_deep(600)))
    elif fault == "delivery":
        world.provider = pl.FakeProvider(outputs(**{pl.DELIVERY_BLOB: b"\xff\xfe"}))
    original_get, original_check = world.hands.get, world.hands.check

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if fault == "seal" and name == "seal":
            return _deep(80)[offset:offset + limit]
        return original_get(h, n, name, offset, limit, timeout=timeout)

    def check(h: str) -> pl.CheckReply:
        reply = original_check(h)
        return pl.CheckReply(reply.fence, {1: "collected"}) if fault == "check" else reply  # type: ignore[dict-item]

    world.hands.get = get  # type: ignore[method-assign]
    world.hands.check = check  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementImportRefused):
        finish(world)
    assert (world.record()["status"], world.record()["error"]) == ("failed", error)


def test_r1_f7_a_late_final_reply_is_refused_after_the_transfer_budget(tmp_path: Path, clock: FakeClock) -> None:
    """r1 F7: the last chunk arriving after the budget must be refused, not accepted because the loop ended."""
    tight = pl.PlacementSettings(enabled=True, chunk_bytes=1 << 20, import_free_floor_bytes=1, import_seconds=10.0)
    world = World(tmp_path, clock, tight)
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if name == "stdout":  # the last blob in sorted order; this server ignores the request timeout
            clock.t += 11
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementImportRefused, match="import_deadline"):
        finish(world)


def test_r1_f7_each_get_carries_what_is_left_of_the_budget(world: World, clock: FakeClock) -> None:
    """r1 F7: a blocked request must be bounded by the remaining transfer budget, not a fresh full one."""
    world.hands.get_delay_s = 2.0
    assert finish(world) == 0
    timeouts = world.hands.get_timeouts
    assert timeouts[0] == world.settings.import_seconds
    assert all(later < earlier for earlier, later in itertools.pairwise(timeouts))


def test_r1_f8_spawning_hold_with_a_live_creator_keeps_its_charge(world: World) -> None:
    """r1 F8: a PID-less spawning hold whose creator lives must keep its charge and its remote run."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, os.getpid(), "live"))
    report = _reconcile(world, record={"status": "spawning"}, creator_alive=True)
    assert report.kept and world.index.entries(SERVER) != []
    assert world.hands.count("release") == 0 and world.h not in world.hands.tombstones


def test_r1_f9_reconnect_clears_only_the_reachability_quarantine(world: World,
                                                                 settings: pl.PlacementSettings) -> None:
    """r1 F9 / R2a: a server back after an outage must become placeable again; a stray quarantine must stay."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    world.hands.reachable = False
    assert _reconcile(world, record={"status": "failed"}).quarantined == [SERVER]
    world.hands.reachable = True
    report = _reconcile(world, record={"status": "failed"})
    assert report.released and not world.index.quarantined(SERVER)
    snaps = {"main": _snap("main", weight="normal"), SERVER: _snap(SERVER)}
    assert pl.place(settings, task_class=pl.ClassReserve("review", 1), snapshots=lambda: snaps,
                    quarantined=world.index.quarantined, now=100.0).server == SERVER
    world.index.quarantine(SERVER, "stray")
    world.index.quarantine(SERVER, "placement_unreachable")  # never downgrades an operator quarantine
    _reconcile(world, record=None)
    assert world.index.quarantine_reason(SERVER) == "stray"


def test_r1_f10_weights_rank_only_servers_that_fit_and_explicit_choices_hold(
        settings: pl.PlacementSettings) -> None:
    """r1 F10: a weight must never admit a server short of reserves, refuse one that fits, or override --server."""
    cls = pl.ClassReserve("review", 10)

    def decide(snaps: dict, server: str | None = None) -> pl.Decision:
        return pl.place(settings, task_class=cls, snapshots=lambda: snaps, quarantined=lambda s: False, now=100.0, server=server)

    main = _snap("main", mem=1, weight="normal")
    assert decide({"main": main, SERVER: _snap(SERVER, mem=8, weight="prefer")}).refused[SERVER] == \
        "does_not_fit"
    assert decide({"main": main, SERVER: _snap(SERVER, mem=15, weight="less_often")}).server == SERVER
    manual = {"main": main, SERVER: _snap(SERVER, mem=20, weight="manual_only")}
    assert decide(manual).refused[SERVER] == "manual_only" and decide(manual).server == "main"
    assert decide(manual, server=SERVER).server == SERVER
    roomy = {"main": main, SERVER: _snap(SERVER, mem=50, weight="prefer")}
    assert decide(roomy, server="main").server == "main"


def test_r1_f13_charge_scan_skips_an_entry_released_mid_scan(world: World,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """r1 F13: a charge released between the listing and its read must not abort the scan of the others."""
    for task in ("a-task", "b-task"):
        world.index.open(pl.Charge(SERVER, task, NONCE, pl.run_hash(task, NONCE), 1, "x"))
    real = pl._read_json

    def read(path: Path) -> dict:
        if path.name.startswith("a-task."):
            world.index.remove(SERVER, "a-task", NONCE)  # released by a concurrent cleanup
        return real(path)

    monkeypatch.setattr(pl, "_read_json", read)
    assert [charge.task_id for charge in world.index.entries(SERVER)] == ["b-task"]


def test_r1_census_upload_refuses_an_offset_outside_the_blob(world: World, settings: pl.PlacementSettings) -> None:
    """r1 census (remote value trusted): a server offset beyond the blob must not end the upload as complete."""
    world.hands.put = lambda *args, **kwargs: 10**9  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementError, match="placement_upload_refused:offset_invalid"):
        pl.upload(world.hands, world.h, {"prompt": b"p" * 20}, settings, world.clock, cancelled=world.run.cancel_marked)


def test_r1_census_upload_reply_after_its_budget_is_refused(world: World, settings: pl.PlacementSettings,
                                                           clock: FakeClock) -> None:
    """r1 census (deadline only before an operation): a put reply after the transfer budget must be refused."""
    original = world.hands.put

    def put(*args: object, timeout: float) -> int:
        clock.t += settings.import_seconds + 1
        return original(*args, timeout=timeout)  # type: ignore[arg-type]

    world.hands.put = put  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementError, match="placement_upload_refused:deadline"):
        pl.upload(world.hands, world.h, {"prompt": b"p" * 20}, settings, clock, cancelled=world.run.cancel_marked)


# ------------------------------------------------------------------------------- review round 2 (Sol, r2)


def test_r2_f8_creator_death_is_proven_before_the_record_is_read(world: World) -> None:
    """r2 F8: a record read before the creator's death can predate its handoff; the live run must keep its charge."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    handed: list[bool] = []

    def creator_alive(charge: pl.Charge) -> bool:
        handed.append(True)  # the creator hands the hold to its supervisor, then exits
        return False

    report = pl.reconcile(world.index, {SERVER: world.hands},
                          read_record=lambda t, n: {"status": "running" if handed else "spawning"},
                          creator_alive=creator_alive, supervisor_alive=lambda r: r["status"] == "running",
                          collect=lambda c: True)
    assert report.kept and world.index.entries(SERVER) != []
    assert world.hands.count("stop") == 0 and world.hands.count("release") == 0


def test_r2_f9_a_lost_cleanup_reply_keeps_the_reachability_quarantine(world: World) -> None:
    """r2 F9: a pass with an unanswered call is not a clean pass; the reachability quarantine must stay."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    world.index.quarantine(SERVER, "placement_unreachable")
    world.hands.lose_release_reply = True
    report = _reconcile(world, record={"status": "failed"})
    assert report.kept and world.index.quarantine_reason(SERVER) == "placement_unreachable"


def test_r2_f9_a_clear_never_removes_a_marker_written_during_the_pass(world: World) -> None:
    """r2 F9: only the marker read before the pass may be cleared; a newer one written meanwhile must stay."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, os.getpid(), "live"))
    world.index.quarantine(SERVER, "placement_unreachable")
    original = world.hands.list

    def list_() -> Mapping[str, pl.Inventory]:
        world.index.quarantine(SERVER, "placement_unreachable")  # another path saw the link drop again
        return original()

    world.hands.list = list_  # type: ignore[method-assign]
    _reconcile(world, record=None, creator_alive=True)  # every call answered: a clean pass
    assert world.index.quarantine_reason(SERVER) == "placement_unreachable"


@pytest.mark.parametrize("when", ["before_cleanup", "after_release", "after_absent_release"])
def test_r2_f5_a_malformed_list_reply_is_never_read_as_absence(world: World, when: str) -> None:
    """r2 F5: a wrong-shaped ``list`` reply must keep the charge and quarantine the server, never prove "gone"."""
    task = "other-task" if when == "after_absent_release" else TASK  # no remote row: released without a stop
    world.index.open(pl.Charge(SERVER, task, NONCE, pl.run_hash(task, NONCE), 4242, "boot"))
    original = world.hands.list
    calls: list[int] = []

    def list_() -> object:
        calls.append(1)
        return original() if when != "before_cleanup" and len(calls) == 1 else []

    world.hands.list = list_  # type: ignore[method-assign]
    report = _reconcile(world, record={"status": "failed"})
    assert world.index.entries(SERVER) != [] and report.released == []
    assert report.unknown == [f"{SERVER}/list"] and world.index.quarantine_reason(SERVER) == "inventory_invalid"
    if when == "before_cleanup":
        assert world.hands.count("release") == 0 and world.hands.count("stop") == 0


@pytest.mark.parametrize("name", [pl.RECEIPT_BLOB, pl.DELIVERY_BLOB])
def test_r2_f6_an_oversized_control_document_is_refused_before_its_fetch(
        tmp_path: Path, clock: FakeClock, name: str) -> None:
    """r2 F6: a receipt or delivery advertised above its own limit must be refused before a byte of it is fetched."""
    tight = pl.PlacementSettings(enabled=True, chunk_bytes=64, import_free_floor_bytes=1, control_doc_bytes=4096)
    padded = outputs()[name] + b" " * 5000  # still valid JSON: only its size is wrong
    world = World(tmp_path, clock, tight, pl.FakeProvider(outputs(**{name: padded})))
    with pytest.raises(pl.PlacementImportRefused, match="control_doc_too_large"):
        finish(world)
    assert not [entry for entry in world.hands.audit if entry[0] == "get" and name in entry[1:]]


def test_r2_f6_the_receipt_identity_is_read_before_the_broker_verifier(
        tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """r2 F6: a receipt naming another run must be refused before ``write_boundary.verify`` compacts anything."""
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(receipt=receipt(1, task="other-task"))))
    verified: list[Path] = []
    monkeypatch.setattr(pl.write_boundary, "verify", lambda path, *args: verified.append(path) or ({}, None))
    with pytest.raises(pl.PlacementImportRefused, match="receipt"):
        finish(world)
    assert verified == []


def test_r2_f3_a_cancel_during_check_fetches_nothing(world: World) -> None:
    """r2 F3: a cancel accepted while ``check`` is in flight must stop the import before any blob is fetched."""
    child = world.run.start(1, "inputs")
    assert child is not None
    original = world.hands.check

    def check(h: str) -> pl.CheckReply:
        reply = original(h)
        if reply.launches.get(1) is not None and reply.launches[1].quiet:
            world.run.cancel("client-1")  # durable while the reply is on its way back
        return reply

    world.hands.check = check  # type: ignore[method-assign]
    assert child.wait(timeout=5) == -15
    assert world.hands.count("get") == 0


def test_r2_f3_a_cancel_mid_transfer_stops_before_the_next_blob(world: World) -> None:
    """r2 F3: a cancel accepted during one blob's transfer must stop the transfer, not only its result."""
    original = world.hands.get
    after: list[tuple[str, int]] = []
    cancelled: list[bool] = []

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if cancelled:
            after.append((name, offset))
        if name == "stdout" and not cancelled:  # a multi-chunk blob: the cancel lands during its first chunk
            cancelled.append(world.run.cancel("client-1") == "cancel_marked")
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    assert finish(world) == -15
    # r3 F3: not the next blob and not the next chunk of this one.
    assert cancelled == [True] and after == [] and not world.run.import_root.joinpath("1.partial").exists()


def test_r2_f14_verification_that_crosses_the_cutoff_never_publishes(
        world: World, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    """r2 F14: a commit whose verification ends after ``publish_by`` must expire, not claim and publish."""
    assert finish(world) == 0
    publish_by = world.record()["hard_deadline"] + world.settings.import_seconds
    clock.t += publish_by - clock.wall() - 0.5
    real = pl._verify_file

    def slow(path: Path, entry: Mapping[str, object]) -> bytes:
        clock.t += 1.0
        return real(path, entry)

    monkeypatch.setattr(pl, "_verify_file", slow)
    assert world.run.commit(world.final) == "timeout"
    assert world.fleet.messages == [] and not world.final.exists()
    assert world.record()["final_delivery"] == {"state": "abandoned", "reason": "expired"}


def test_r2_f10_explicit_main_reads_no_remote_state(settings: pl.PlacementSettings) -> None:
    """r2 F10: ``--server main`` must not fail because a remote snapshot, charge or quarantine read fails."""

    def unavailable(*args: object) -> object:
        raise pl.HandsUnreachable("capacity")

    decision = pl.place(settings, task_class=pl.ClassReserve("review", 1), snapshots=unavailable,
                        quarantined=unavailable, now=100.0, server="main")
    assert decision.server == "main"


def test_r2_f7_an_upload_acknowledgement_that_never_advances_is_refused(
        world: World, settings: pl.PlacementSettings) -> None:
    """r2 F7: a reply that accepts a chunk without committing it must end the upload, not resend it forever."""
    original = world.hands.put
    world.hands.put = lambda h, name, sha, total, offset, chunk, *, timeout: offset  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementError, match="placement_upload_refused:no_progress"):
        pl.upload(world.hands, world.h, {"prompt": b"p" * 20}, settings, world.clock, cancelled=world.run.cancel_marked)
    world.hands.put = original  # type: ignore[method-assign]
    pl.upload(world.hands, world.h, {"empty": b""}, settings, world.clock, cancelled=world.run.cancel_marked)  # an empty blob completes at offset 0


def test_r2_f12_a_directory_another_writer_created_is_synced_again(world: World,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """r2 F12: a shared index directory created (not yet synced) by another writer must still be synced."""
    (world.index.root / SERVER).mkdir(parents=True)  # the other writer paused before its parent fsync
    synced: list[Path] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    world.index.open(pl.Charge(SERVER, "other-task", NONCE, "h", 1, "x"))
    assert {world.state, world.index.root, world.index.root / SERVER} <= set(synced)


def test_r2_f9_marker_check_and_change_hold_the_marker_lock(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """r2 F9: deciding on the current marker and changing it must be one step, or a stale decision erases a newer
    operator quarantine. A held flock refuses a second non-blocking one, even from this process."""
    unlocked: list[str] = []
    lock = world.index.root / SERVER / ".quarantine.lock"

    def probe(action: str) -> None:
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        else:
            unlocked.append(action)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    real_write, real_unlink = pl._write_json, pl._unlink_durable

    def write(path: Path, doc: Mapping[str, object], **kwargs: object) -> None:
        if path.name == ".quarantine":
            probe("write")
        real_write(path, doc, **kwargs)  # type: ignore[arg-type]

    def unlink(path: Path) -> None:
        if path.name == ".quarantine":
            probe("clear")
        real_unlink(path)

    monkeypatch.setattr(pl, "_write_json", write)
    monkeypatch.setattr(pl, "_unlink_durable", unlink)
    world.index.quarantine(SERVER, "placement_unreachable")
    observed = world.index.quarantine_marker(SERVER)
    assert observed is not None and world.index.clear_quarantine_if(SERVER, observed)
    assert unlocked == []


@pytest.mark.parametrize("invocation", ["", "x" * 200, "../unit", 7])
def test_r2_census_a_start_reply_that_names_no_valid_invocation_is_refused(world: World, invocation: object) -> None:
    """r2 census (remote value trusted): the invocation id is stored and matched against the seal, so it must be a
    bounded identifier; any other reply is an unknown start, fenced and settled typed."""
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        original(h, n, digest)
        return invocation  # type: ignore[return-value]

    world.hands.start = start  # type: ignore[method-assign]
    assert world.run.start(1, "inputs") is None
    assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_start_unknown")


def test_r2_census_a_result_path_that_climbs_out_of_the_state_directory_is_refused(world: World,
                                                                                    tmp_path: Path) -> None:
    """r2 census (durable root): the containment test is lexical, so a ``..`` segment must not reach outside it."""
    assert finish(world) == 0
    escape = world.state / ".." / "escaped" / "final.json"
    assert world.run.commit(escape) == "failed"
    assert world.record()["error"] == "placement_path_invalid"
    assert not (tmp_path / "escaped").exists() and world.fleet.messages == []


# ------------------------------------------------------------------------------- review round 3 (Sol, r3)


def _refuse(*args: object, **kwargs: object) -> None:
    raise pl.HandsRefused("busy")


def test_r3_f15_a_refused_cleanup_after_an_ambiguous_start_settles_and_quarantines(world: World) -> None:
    """r3 F15: after a lost start reply the start may have run; a refused fence proves nothing, so the run must
    settle typed and the server leave placement instead of the launch staying ``starting``."""
    world.hands.lose_start_reply = True
    world.hands.stop = _refuse  # type: ignore[method-assign]
    assert world.run.start(1, "inputs") is None
    record = world.record()
    assert (record["status"], record["error"]) == ("failed", "placement_stop_refused")
    assert record["launches"]["1"]["state"] == "unknown"
    # s1 F9: an answer that refuses is not a lost link; a clean list pass must not lift it.
    assert world.index.quarantine_reason(SERVER) == "remote_refused"


@pytest.mark.parametrize("site", ["cancel", "check", "terminate"])
def test_r3_census_a_refused_reply_on_a_stop_or_check_path_is_typed_and_quarantines(world: World, site: str) -> None:
    """r3 census (F15 class): every stop or check whose refusal leaves remote state unproven quarantines the
    server, and a refused ``check`` settles a typed failure instead of escaping untyped."""
    child = world.run.start(1, "inputs")
    assert child is not None
    if site == "cancel":
        world.hands.stop = _refuse  # type: ignore[method-assign]
        assert world.run.cancel("client-1") == "cancel_marked"
    elif site == "check":
        world.hands.check = _refuse  # type: ignore[method-assign]
        with pytest.raises(pl.PlacementError, match="placement_check_refused:busy"):
            child.wait(timeout=3)
        assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_check_refused:busy")
    else:
        world.hands.stop = _refuse  # type: ignore[method-assign]
        child.terminate()
        # s1 F15: the unit may still run; the wait must end typed rather than poll a live unit forever.
        with pytest.raises(pl.PlacementError, match="placement_stop_refused"):
            child.wait()
        assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_stop_refused")
    assert world.index.quarantine_reason(SERVER) == "remote_refused"


def test_r3_f9_a_malformed_cleanup_check_reply_is_not_a_clean_pass(world: World) -> None:
    """r3 F9: an invalid ``check`` reply during cleanup is not "busy": it must not let the pass clear quarantine."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    world.index.quarantine(SERVER, "placement_unreachable")
    world.hands.check = lambda h: "quiet"  # type: ignore[method-assign,assignment,return-value]
    report = _reconcile(world, record={"status": "failed"})
    assert world.index.entries(SERVER) != [] and report.unknown == [f"{SERVER}/check"]
    assert world.index.quarantine_reason(SERVER) == "check_invalid"


def test_r3_f5_an_identity_invalid_row_after_release_is_not_evidence_of_absence(world: World) -> None:
    """r3 F5: a post-release ``list`` whose rows do not prove their identity must not authorize deleting a charge."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    original = world.hands.list
    calls: list[int] = []

    def list_() -> Mapping[str, pl.Inventory]:
        calls.append(1)
        if len(calls) == 1:
            return original()
        return {pl.run_hash("other-task", NONCE): pl.Inventory("not-the-hashed-task", NONCE, (1,))}

    world.hands.list = list_  # type: ignore[method-assign]
    report = _reconcile(world, record={"status": "failed"})
    assert world.index.entries(SERVER) != [] and report.released == []
    assert world.index.quarantine_reason(SERVER) == "inventory_invalid"


def test_r3_f6_a_read_only_receipt_listing_draft_paths_is_refused_before_the_verifier(
        tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """r3 F6: only a write run drafts files; the verifier would write a remote path list to disk before refusing."""
    doc = json.loads(receipt(1))
    doc["import"]["paths"] = [{"path": "x" * 50}] * 100
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(receipt=json.dumps(doc).encode())))
    verified: list[Path] = []
    monkeypatch.setattr(pl.write_boundary, "verify", lambda path, *args: verified.append(path) or ({}, None))
    with pytest.raises(pl.PlacementImportRefused, match="receipt"):
        finish(world)
    assert verified == []


def test_r3_census_a_cancel_during_upload_stops_the_next_request(world: World, settings: pl.PlacementSettings) -> None:
    """r3 census (F3 class): a cancel accepted while inputs upload must stop the next chunk request."""
    original = world.hands.put
    puts: list[int] = []

    def put(h: str, name: str, sha256: str, total: int, offset: int, chunk: bytes, *, timeout: float) -> int:
        puts.append(offset)
        if len(puts) == 1:
            assert world.run.cancel("client-1") == "cancel_marked"
        return original(h, name, sha256, total, offset, chunk, timeout=timeout)

    world.hands.put = put  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementError, match="placement_upload_cancelled"):
        pl.upload(world.hands, world.h, {"prompt": b"p" * 200}, settings, world.clock,
                  cancelled=world.run.cancel_marked)
    assert puts == [0]


def test_r3_census_a_cancelled_quiet_launch_without_a_seal_ends_cancelled_not_seal_missing(world: World) -> None:
    """r3 census (F3 class): the durable mark is read before the seal is required, so a cancelled run whose unit
    left no seal ends ``-15`` and ``cancelled``, never as a raised ``seal_missing`` failure."""
    world.hands.fail_seal = True
    child = world.run.start(1, "inputs")
    assert child is not None
    world.hands.stop = lambda h, *, linger=False: None  # type: ignore[method-assign]  # the unit already ended
    assert world.run.cancel("client-1") == "cancel_marked"
    assert child.stopped is False and child.wait(timeout=3) == -15
    assert world.run.commit(world.final) == "cancelled"
    assert (world.record()["status"], world.record()["error"]) == ("cancelled", None)


# ------------------------------------------------------------------- successor PR, review round 1 (Sol, s1)


def test_s1_f15_a_stray_is_recorded_and_quarantined_even_when_its_stop_is_refused(world: World) -> None:
    """s1 F15: the stray is established before the stop; a refused or lost stop must not undo its quarantine."""
    world.hands.stop = _refuse  # type: ignore[method-assign]
    report = _reconcile(world, record=None)
    assert report.strays == [f"{SERVER}/{world.h}"]
    assert world.index.quarantine_reason(SERVER) == "stray"


def test_s1_f9_a_refused_cancel_stop_keeps_its_quarantine_through_a_clean_pass(world: World) -> None:
    """s1 F9: a list reply proves the link, not that the refused stop took effect on a run the pass skipped."""
    child = world.run.start(1, "inputs")
    assert child is not None
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    original = world.hands.stop
    world.hands.stop = _refuse  # type: ignore[method-assign]
    assert world.run.cancel("client-1") == "cancel_marked"
    world.hands.stop = original  # type: ignore[method-assign]
    _reconcile(world, record={"status": "running"}, supervisor_alive=True)
    assert world.index.quarantine_reason(SERVER) == "remote_refused"


def test_s1_f9_a_malformed_check_while_waiting_sets_the_same_sticky_quarantine(world: World) -> None:
    """s1 F9: invalid check evidence keeps the server out of placement on the wait path as on the cleanup path."""
    child = world.run.start(1, "inputs")
    assert child is not None
    world.hands.check = lambda h: pl.CheckReply(False, {1: "quiet"})  # type: ignore[method-assign,dict-item]
    with pytest.raises(pl.PlacementImportRefused, match="check_invalid"):
        child.wait(timeout=3)
    assert world.index.quarantine_reason(SERVER) == "check_invalid"


@pytest.mark.parametrize("gate", ["refused", None])
def test_s1_f16_a_quiet_sealed_launch_without_a_passed_gate_is_never_imported(world: World, gate: object) -> None:
    """s1 F16: the gate is the launch's authorization; a seal next to a refused or missing gate is contradictory
    evidence and must end typed with nothing fetched."""
    child = world.run.start(1, "inputs")
    assert child is not None
    original = world.hands.check

    def check(h: str) -> pl.CheckReply:
        reply = original(h)
        state = reply.launches[1]
        return pl.CheckReply(reply.fence, {1: pl.LaunchState(state.loaded, state.cgroup_present, gate, True)})

    world.hands.check = check  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementImportRefused, match="gate_not_passed"):
        child.wait(timeout=3)
    assert world.hands.count("get") == 0 and world.record()["error"] == "placement_import_refused:gate_not_passed"


def test_s1_f3_a_cancel_during_a_sealless_check_ends_cancelled_not_seal_missing(world: World) -> None:
    """s1 F3: a cancel that lands while ``check`` is in flight must win the caller-visible outcome too."""
    world.hands.fail_seal = True
    child = world.run.start(1, "inputs")
    assert child is not None
    original = world.hands.check

    def check(h: str) -> pl.CheckReply:
        reply = original(h)
        if reply.launches[1].quiet and not world.run.cancel_marked():
            world.run.cancel("client-1")
        return reply

    world.hands.check = check  # type: ignore[method-assign]
    assert child.wait(timeout=3) == -15
    assert (world.record()["status"], world.record()["error"]) == ("cancelled", None)


def test_s1_f3_a_late_reply_after_a_cancel_leaves_no_private_staging(world: World, clock: FakeClock) -> None:
    """s1 F3: a cancel accepted while a GET is in flight whose reply then misses the budget must end cancelled and
    remove the partial import, not raise ``import_deadline`` and leave it behind."""
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if name == "final" and not world.run.cancel_marked():
            world.run.cancel("client-1")
            clock.t += world.settings.import_seconds + 1  # this reply arrives after the transfer budget
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    assert finish(world) == -15
    assert world.record()["status"] == "cancelled"
    assert not world.run.import_root.joinpath("1.partial").exists()


def test_s1_census_a_refused_cleanup_stop_quarantines_the_server(world: World) -> None:
    """s1 census (F9/F15 class): a server that refuses to stop a run main must clean up keeps the charge and
    leaves placement until an operator decides."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    world.hands.stop = _refuse  # type: ignore[method-assign]
    report = _reconcile(world, record={"status": "failed"})
    assert report.kept and world.index.entries(SERVER) != []
    assert world.index.quarantine_reason(SERVER) == "remote_refused"


def _lose_stop(h: str, *, linger: bool = False) -> None:
    raise pl.HandsReplyLost("stop")


def test_s1_f15_an_unanswered_child_stop_ends_the_wait_typed_instead_of_trusting_a_later_reply(world: World) -> None:
    """s1 F15 (defect class: a stop whose effect is unproven still lets the wait settle on a later reply): a lost
    stop reply leaves the unit possibly running, so the next poll must end typed, never import or wait on."""
    child = world.run.start(1, "inputs")
    assert child is not None
    world.hands.stop = _lose_stop  # type: ignore[method-assign]
    child.terminate()
    with pytest.raises(pl.PlacementError, match="placement_stop_unproven"):
        child.wait()
    assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_stop_unproven")
    assert world.index.quarantine_reason(SERVER) == "placement_unreachable"


@pytest.mark.parametrize("reason", ["stray", "inventory_invalid", "check_invalid", "remote_refused", "stop_unconfirmed"])
def test_s1_f9_an_operator_quarantine_survives_a_later_reachability_reason_and_a_clean_pass(
        world: World, reason: str) -> None:
    """s1 F9 (defect class: an operator reason demoted to a reachability reason, which a clean pass then lifts):
    every reason that needs an operator outlives a later link drop and the clean pass after it."""
    world.index.quarantine(SERVER, reason)
    world.index.quarantine(SERVER, "placement_unreachable")
    world.hands.runs.clear()
    _reconcile(world, record=None)
    assert world.index.quarantine_reason(SERVER) == reason


def test_s1_f9_a_refused_inventory_list_quarantines_the_server(world: World) -> None:
    """s1 F9 (defect class: a refusal on a reconcile call read as a lost reply): a server that refuses to list its
    runs answered without proving them, so it leaves placement until an operator decides."""
    world.hands.list = _refuse  # type: ignore[method-assign,assignment]
    report = _reconcile(world, record=None)
    assert report.strays == [] and report.quarantined == [SERVER]
    assert world.index.quarantine_reason(SERVER) == "remote_refused"


# ------------------------------------------------------------------- successor PR, review round 2 (Sol, s2)


@pytest.mark.parametrize("stop", [_refuse, _lose_stop], ids=["refused", "lost"])
def test_s2_f15_an_accepted_cancel_whose_stop_is_unproven_ends_the_wait_cancelled(
        world: World, stop: Callable[..., None]) -> None:
    """s2 F15 (defect class: a stop whose effect is unproven leaves a waiter polling a unit that keeps running):
    a PID-less cancel whose stop is refused or unanswered must still settle the wait as cancelled."""
    world.provider = pl.FakeProvider(outputs(), linger=True)  # check keeps reporting the unit loaded
    child = world.run.start(1, "inputs")
    assert child is not None
    world.hands.stop = stop  # type: ignore[method-assign]
    assert world.run.cancel("client-1") == "cancel_marked"
    assert child.wait(timeout=5) == -15
    assert (world.record()["status"], world.record()["error"]) == ("cancelled", None)
    assert world.run.commit(world.final) == "cancelled" and not world.final.exists()
    assert world.index.quarantine_reason(SERVER) == ("remote_refused" if stop is _refuse else "placement_unreachable")


def test_s2_f9_a_malformed_check_in_start_cleanup_sets_the_sticky_check_invalid_quarantine(world: World) -> None:
    """s2 F9 (defect class: invalid check evidence quarantined as a reachability reason a clean pass lifts): the
    start cleanup must treat it as poll and reconcile do."""
    world.hands.lose_start_reply = True
    original = world.hands.check
    world.hands.check = lambda h: "quiet"  # type: ignore[method-assign,assignment,return-value]
    assert world.run.start(1, "inputs") is None
    assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_check_invalid")
    world.hands.check = original  # type: ignore[method-assign]
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    _reconcile(world, record=None, creator_alive=True)  # skips the charge; a list-only pass answers cleanly
    assert world.index.quarantine_reason(SERVER) == "check_invalid"


def test_s2_f17_a_failed_stray_stop_never_stops_the_scan_of_later_strays(world: World) -> None:
    """s2 F17 (defect class: one run's refused remote call aborts a loop over independent runs): every later
    stray is still recorded and sent its stop."""
    other = world.hands.add_run("cto-test-other", NONCE)
    stopped: list[str] = []
    first = min(world.h, other)

    def stop(h: str, *, linger: bool = False) -> None:
        stopped.append(h)
        if h == first:
            raise pl.HandsRefused("busy")

    world.hands.stop = stop  # type: ignore[method-assign]
    report = _reconcile(world, record=None)
    assert report.strays == [f"{SERVER}/{h}" for h in sorted((world.h, other))]
    assert stopped == sorted((world.h, other)) and world.index.quarantine_reason(SERVER) == "stray"


def test_s2_f3_a_cancel_during_a_correction_import_discards_every_launch_staging(
        world: World, clock: FakeClock) -> None:
    """s2 F3 (defect class: a run settled outside commit keeps private staging): a cancel that wins during a late
    GET of correction launch 2 must also remove launch 1's verified files."""
    assert finish(world) == 0
    world.provider = pl.FakeProvider(outputs(2))
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if n == 2 and name == "final" and not world.run.cancel_marked():
            world.run.cancel("client-1")
            clock.t += world.settings.import_seconds + 1
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    assert finish(world, 2) == -15
    assert not world.run.import_root.exists()  # gone when the wait ends, before any commit
    assert world.run.commit(world.final) == "cancelled" and not world.final.exists()


@pytest.mark.parametrize("path", ["supervisor_death", "commit_after_failure"])
def test_s2_census_a_run_settled_outside_commit_keeps_no_private_staging(world: World, path: str) -> None:
    """s2 census (F3 class): an uncommitted run settled by crash recovery or by a failure before commit can never
    promote, so no launch's verified files stay behind."""
    assert finish(world) == 0
    assert world.run.import_root.joinpath("1").exists()
    if path == "supervisor_death":
        assert world.run.recover_after_supervisor_death() == "crashed"
    else:
        assert world.run.fail("placement_test_failure") == "failed"
        assert world.run.commit(world.final) == "failed"
    assert not world.run.import_root.exists() and not world.final.exists()


# ---------------------------------------------- redesign (#2222): one locked settle-and-discard path, r3 findings


def _watch(child: pl.RemoteChild, clock: FakeClock, until: float) -> int | None:
    """``watchdog.communicate``'s wait: short timeouts, so a cancel is read between them."""
    while clock.t < until:
        try:
            return child.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
    return None


def _default_pace(world: World) -> pl.PlacementSettings:
    """The world's run on the default intervals and grace (every other setting stays the fixture's)."""
    default = pl.PlacementSettings()
    world.settings = world.run.settings = replace(
        world.settings, retry_interval_s=default.retry_interval_s, stop_check_interval_s=default.stop_check_interval_s,
        unreachable_grace_s=default.unreachable_grace_s)
    return world.settings


def test_default_interval_checks_rarely_and_still_sees_a_finished_run(world: World, clock: FakeClock) -> None:
    """#3233 (defect class: a check a second costs the peer more CPU than the worker, or a rarer one misses the end):
    a running launch is checked once per 15 seconds, and one that ends is imported within that time."""
    assert _default_pace(world).retry_interval_s == 15.0
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    assert _watch(child, clock, clock.t + 150) is None
    assert 10 <= world.hands.count("check") <= 11
    world.hands.stop(world.h, linger=True)  # the unit ends by itself: no stop of main's
    ended = clock.t
    assert _watch(child, clock, ended + 60) == 0
    assert clock.t - ended <= 15.0 + 0.1


@pytest.mark.parametrize("stop", ["cancel", "terminate", "linger"])
def test_a_stop_or_cancel_is_not_paced_by_the_check_interval(world: World, clock: FakeClock, stop: str) -> None:
    """#3233 (defect class: a longer check interval also delays what follows a stop): right after a check that found
    the unit running, a stop or cancel is confirmed within a second, not at the next 15-second check."""
    _default_pace(world)
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    assert _watch(child, clock, clock.t + 0.5) is None and world.hands.count("check") == 1
    began = clock.t
    if stop == "cancel":
        world.run.cancel("client-1")
    else:
        child.terminate() if stop == "terminate" else child.end_lingering()
    assert _watch(child, clock, began + 60) == (0 if stop == "linger" else -15)
    assert clock.t - began <= 1.0


@pytest.mark.parametrize("pace", ["fixture", "default"])
@pytest.mark.parametrize("stop", ["cancel", "terminate", "linger", "short_waits"])
def test_w_f15_a_stopped_unit_that_never_quiesces_ends_the_wait_within_the_grace(
        world: World, clock: FakeClock, stop: str, pace: str) -> None:
    """r3 F15 (defect class: a stop was answered but its effect never shows, so the wait polls forever): a unit
    whose cgroup a double-forked child holds after a cancel, a fenced terminate or a linger stop must end the wait
    once ``unreachable_grace_s`` passes since the stop (across short ``wait`` calls too), settled through the one
    exit, with the charge kept and the server quarantined until an operator decides. The default check interval
    does not move that deadline (#3233)."""
    if pace == "default":
        _default_pace(world)
    world.provider = pl.FakeProvider(outputs(), linger=True, hold_cgroup=True)
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    child = world.run.start(1, "inputs")
    assert child is not None
    began = clock.t
    if stop in ("cancel", "short_waits"):
        assert world.run.cancel("client-1") == "cancel_marked"
        codes: list[int] = []
        for _ in range(int(world.settings.unreachable_grace_s) + 2 if stop == "short_waits" else 1):
            try:
                codes.append(child.wait(timeout=1) if stop == "short_waits" else child.wait())
            except subprocess.TimeoutExpired:
                continue
            break
        assert codes == [-15]
        assert (world.record()["status"], world.record()["error"]) == ("cancelled", None)
    else:
        child.terminate() if stop == "terminate" else child.end_lingering()
        with pytest.raises(pl.PlacementError, match="placement_stop_unconfirmed"):
            child.wait()
        assert (world.record()["status"], world.record()["error"]) == ("failed", "placement_stop_unconfirmed")
    assert world.settings.unreachable_grace_s < clock.t - began <= world.settings.unreachable_grace_s + 2
    assert world.index.entries(SERVER) != [] and world.hands.count("get") == 0
    assert _reconcile(world, record=world.record()).kept  # still loaded: the charge stays until it quiesces
    assert world.index.entries(SERVER) != []
    assert world.index.quarantine_reason(SERVER) == "stop_unconfirmed"  # a clean pass does not lift it


def test_w_f18_a_start_overtaken_by_a_release_is_refused_released_and_never_left_starting(world: World) -> None:
    """r3 F18 (defect class: a remote release interleaves with an in-flight start): a cancel whose stop is refused
    settles the run early and reconciliation releases it while ``start`` is on its way; the start must be refused
    ``released`` as one step, and the record must show the launch stopped, not ``starting``."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    original_stop = world.hands.stop

    def overtaken(h: str, n: int) -> pl.FakeProvider:
        world.hands.stop = _refuse  # type: ignore[method-assign]
        assert world.run.cancel("client-1") == "cancel_marked"  # settles at once: the stop is unproven
        world.hands.stop = original_stop  # type: ignore[method-assign]
        assert _reconcile(world, record=world.record()).released
        return pl.FakeProvider(outputs())

    world.hands.provider = overtaken
    assert world.run.start(1, "inputs") is None
    record = world.record()
    assert (record["status"], record["launches"]["1"]["state"]) == ("cancelled", "stopped")
    assert world.hands.provider_execs == 0 and world.h not in world.hands.runs


@pytest.mark.parametrize("path", ["recover_starting", "supervisor_death"])
def test_w_f18_recovery_fences_a_starting_launch_of_a_run_that_already_settled(world: World, path: str) -> None:
    """r3 F18 (same class, recovery side): a supervisor that died with a launch at ``starting`` in a run settled
    meanwhile must still fence and record it after a restart or in death recovery, never leave it ``starting``."""
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        original(h, n, digest)
        raise Killed

    world.hands.start = start  # type: ignore[method-assign]
    with pytest.raises(Killed):
        world.run.start(1, "inputs")
    assert world.run.fail("placement_test_failure") == "failed"
    if path == "recover_starting":
        world.run.recover_starting()
    else:
        assert world.run.recover_after_supervisor_death() == "failed"
    record = world.record()
    assert record["launches"]["1"]["state"] == "stopped" and world.hands.runs[world.h].fence
    assert (record["status"], record["error"]) == ("failed", "placement_test_failure")


@pytest.mark.parametrize("exit_", ["get_on_time", "quiet_check", "start", "cancel_unproven", "terminated"])
def test_w_f3_every_cancelled_exit_removes_every_launch_staging_when_it_returns(
        world: World, exit_: str) -> None:
    """r3 F3 (defect class: an exit that ends a run leaves private staging until a later commit): with launch 1
    imported, each ordinary cancel exit (a GET answered in time, the quiet check, ``start`` reading the mark, a
    cancel whose stop is unproven) must remove every launch's staging before it returns."""
    assert finish(world) == 0
    assert world.run.import_root.joinpath("1").exists()
    world.provider = pl.FakeProvider(outputs(2))
    if exit_ == "get_on_time":
        original = world.hands.get

        def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
            if n == 2 and name == "final" and not world.run.cancel_marked():
                world.run.cancel("client-1")
            return original(h, n, name, offset, limit, timeout=timeout)

        world.hands.get = get  # type: ignore[method-assign]
        assert finish(world, 2) == -15
    elif exit_ == "quiet_check":
        child = world.run.start(2, "inputs")
        assert child is not None and world.run.cancel("client-1") == "cancel_marked"
        assert child.wait(timeout=3) == -15
    elif exit_ == "start":
        world.provider = pl.FakeProvider(outputs(2), linger=True)
        assert world.run.start(2, "inputs") is not None
        assert world.run.cancel("client-1") == "cancel_marked"  # launch 2 is stopped by name; its wait settles
        assert world.record()["status"] == "running" and world.run.import_root.exists()
        assert world.run.start(3, "inputs") is None and world.hands.count("start") == 2
    elif exit_ == "terminated":
        world.provider = pl.FakeProvider(outputs(2), linger=True)
        child = world.run.start(2, "inputs")
        assert child is not None
        child.terminate()  # the watchdog's fenced stop, then the client's cancel
        assert world.run.cancel("client-1") == "cancel_marked"
        assert child.wait(timeout=3) == -15
    else:
        world.hands.stop = _lose_stop  # type: ignore[method-assign]
        assert world.run.cancel("client-1") == "cancel_marked"
    assert not world.run.import_root.exists()
    assert world.record()["status"] == "cancelled"
    assert world.run.commit(world.final) == "cancelled" and world.fleet.messages == []


def test_w_census_staging_removed_under_a_running_import_ends_typed(world: World) -> None:
    """Redesign census (defect class: a concurrent settle removes the staging a transfer is writing): the import's
    filesystem error must end through the one exit (here ``cancelled``), never escape the wait untyped."""
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if name == "final" and not world.run.cancel_marked():
            world.hands.stop = _refuse  # type: ignore[method-assign]
            world.run.cancel("client-1")  # settles now and removes the staging under this transfer
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    assert finish(world) == -15
    assert world.record()["status"] == "cancelled" and not world.run.import_root.exists()


def test_w_census_a_delivery_without_a_publisher_fails_before_the_claim(tmp_path: Path, clock: FakeClock,
                                                                         settings: pl.PlacementSettings) -> None:
    """Redesign census (defect class: an exit after the durable claim that settles nothing): a run whose delivery
    cannot be published must fail before it claims, so no promotion or open publication is left behind."""
    world = World(tmp_path, clock, settings)
    world.run.publisher = None
    finish(world)
    assert world.run.commit(world.final) == "failed"
    record = world.record()
    assert (record["error"], record["committed"]) == ("placement_publisher_missing", False)
    assert not world.final.exists() and not world.run.import_root.exists()


def test_w_census_a_publication_that_errors_is_unknown_and_never_resent(world: World) -> None:
    """Redesign census (defect class: a publication exit that leaves the run open): a publisher error that proves
    nothing about Fleet must record the publication ``unknown``, settle the run and never publish again."""

    def broken(key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        raise RuntimeError("connection reset")

    finish(world)
    world.fleet.publish = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        world.run.commit(world.final)
    record = world.record()
    assert (record["status"], record["error"]) == ("failed", "placement_publish_unknown")
    assert (record["final_delivery"]["state"], record["final_delivery"]["reason"]) == ("unknown", "publish_error")
    assert world.run.commit(world.final) == "failed" and world.fleet.messages == []


def test_w_census_a_failure_during_an_open_publication_never_overrides_it(world: World) -> None:
    """Redesign census (defect class: a late exit reopens a committed run's outcome): ``fail`` while the one
    publication is open must leave the run to it, so a published message never sits under a failed record."""
    inner: list[str] = []
    original = world.fleet.publish

    def publish(key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        inner.append(world.run.fail("placement_watchdog"))
        return original(key, channel, sender, recipient, body)

    world.fleet.publish = publish  # type: ignore[method-assign]
    finish(world)
    assert world.run.commit(world.final) == "done"
    assert inner == ["running"] and len(world.fleet.messages) == 1 and world.record()["error"] is None


@pytest.mark.parametrize("exit_", ["commit", "cancel", "start", "prepare", "recover"])
def test_w_census_a_crash_between_the_settle_and_the_discard_leaves_a_settled_run(
        world: World, monkeypatch: pytest.MonkeyPatch, exit_: str) -> None:
    """Consult (defect class: staging removed before the settle is durable): the one exit writes the terminal
    record first, so a crash before the staging goes finds the run settled, and every later exit that reads the
    settled record removes it."""
    assert finish(world) == 0
    real = pl.shutil.rmtree

    def die(path: object, *args: object, **kwargs: object) -> None:
        raise Killed

    monkeypatch.setattr(pl.shutil, "rmtree", die)
    with pytest.raises(Killed):
        world.run.fail("placement_test_failure")
    monkeypatch.setattr(pl.shutil, "rmtree", real)
    assert world.record()["status"] == "failed" and world.run.import_root.exists()
    if exit_ == "commit":
        assert world.run.commit(world.final) == "failed"
    elif exit_ == "cancel":
        assert world.run.cancel("client-1") == "already_terminal"
    elif exit_ == "start":
        assert world.run.start(2, "inputs") is None
    elif exit_ == "prepare":
        assert world.run.prepare(SPEC) is False
    else:
        assert world.run.recover_after_supervisor_death() == "failed"
    assert not world.run.import_root.exists() and world.record()["status"] == "failed"
    assert world.fleet.messages == [] and not world.final.exists()


def test_w_census_only_the_commit_owner_settles_a_committed_run(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Consult (defect class: another exit decides a committed run): a claim made durable just before its owner
    died, with no delivery and no promotion pending, must not be settled by ``fail``; death recovery decides it."""
    files = outputs()
    del files[pl.DELIVERY_BLOB]
    world.provider = pl.FakeProvider(files)
    assert finish(world) == 0
    real = pl.PlacementRun._close

    def owner_dies(self: pl.PlacementRun, record: dict, status: str, error: str | None, *,
                   commit_owner: bool = False) -> str:
        if commit_owner:
            raise Killed
        return real(self, record, status, error, commit_owner=commit_owner)

    monkeypatch.setattr(pl.PlacementRun, "_close", owner_dies)
    with pytest.raises(Killed):
        world.run.commit(None)
    monkeypatch.setattr(pl.PlacementRun, "_close", real)
    assert world.record()["committed"] is True
    assert world.run.fail("placement_watchdog") == "running"
    assert world.run.recover_after_supervisor_death() == "crashed"


def test_w_census_a_result_path_inside_the_staging_is_refused(world: World) -> None:
    """Consult (defect class: the one exit's discard removes a delivered result): a promotion destination inside
    the staging root, which the settle removes, must be refused before the claim."""
    assert finish(world) == 0
    assert world.run.commit(world.run.import_root / "final.json") == "failed"
    record = world.record()
    assert (record["error"], record["committed"]) == ("placement_path_invalid", False)
    assert world.fleet.messages == []


def test_w_census_the_first_operator_reason_stands_against_a_later_operator_reason(world: World) -> None:
    """U05 survivor (defect class: a later sticky quarantine reason replaces the first): the reason an operator
    must read first is never overwritten by a second reason that also needs an operator."""
    world.index.quarantine(SERVER, "stray")
    world.index.quarantine(SERVER, "check_invalid")
    assert world.index.quarantine_reason(SERVER) == "stray"


def test_w_f15_an_unanswered_check_after_a_stop_ends_at_the_stop_deadline(world: World, clock: FakeClock) -> None:
    """Consult (F15 class, unanswered side): a stop answered but followed by silence must end the wait at the
    stop's own deadline, not restart the clock when the silence begins."""
    world.provider = pl.FakeProvider(outputs(), linger=True, hold_cgroup=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    original = world.hands.check
    answered: list[int] = []

    def check(h: str) -> pl.CheckReply:
        if len(answered) < 8:
            answered.append(1)
            return original(h)
        raise pl.HandsReplyLost("check")

    world.hands.check = check  # type: ignore[method-assign]
    began = clock.t
    assert world.run.cancel("client-1") == "cancel_marked"
    assert child.wait() == -15
    assert clock.t - began <= world.settings.unreachable_grace_s + 2


def test_w_census_a_cancel_after_the_wait_settles_at_once(world: World) -> None:
    """Consult (defect class: a cancel whose settlement waits on a waiter that already returned): a cancel after
    the import, before commit, finds every launch quiet and settles there, with no stop and no staging left."""
    assert finish(world) == 0
    assert world.run.cancel("client-1") == "cancel_marked"
    assert world.record()["status"] == "cancelled" and not world.run.import_root.exists()
    assert world.hands.count("stop") == 0 and world.run.commit(world.final) == "cancelled"


def test_w_census_prepare_of_a_settled_run_sends_nothing(tmp_path: Path, clock: FakeClock,
                                                        settings: pl.PlacementSettings) -> None:
    """Consult (defect class: a remote call made for a run that is already over): ``prepare`` after a cancel must
    not reach the server."""
    world = World(tmp_path, clock, settings, prepare=False)
    assert world.run.cancel("client-1") == "cancel_marked" and world.record()["status"] == "cancelled"
    assert world.run.prepare(SPEC) is False and world.hands.count("prepare") == 0


def test_w_f18_a_late_start_reply_never_overwrites_a_proven_stop(world: World) -> None:
    """Consult (F18 class): a start reply that arrives after cleanup proved the launch stopped records its
    invocation but keeps ``stopped``; the child ends without an import."""
    original = world.hands.start

    def start(h: str, n: int, digest: str) -> str:
        invocation = original(h, n, digest)
        world.run.recover_starting()  # a restarted supervisor fenced and checked it meanwhile
        return invocation

    world.hands.start = start  # type: ignore[method-assign]
    child = world.run.start(1, "inputs")
    record = world.record()
    assert record["launches"]["1"]["state"] == "stopped" and record["launches"]["1"]["invocation_id"]
    assert child is not None
    with pytest.raises(pl.PlacementError, match="placement_settled"):
        child.wait(timeout=3)
    assert world.hands.count("get") == 0


def test_w_census_a_get_overtaken_by_a_release_is_a_typed_refusal(world: World) -> None:
    """Consult (defect class: a release interleaves with a delayed remote request): a GET the release overtook must
    be refused ``released`` by the host and end typed on main, never a lookup error."""
    world.index.open(pl.Charge(SERVER, TASK, NONCE, world.h, 4242, "boot"))
    original = world.hands.get

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if name == "final":
            assert _reconcile(world, record={"status": "failed"}).released
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementImportRefused, match="get_released"):
        finish(world)


def test_w_census_an_import_after_the_settle_creates_no_staging(world: World) -> None:
    """Consult (defect class: staging created after the settle that removes it): an import that begins once the
    run is over must stop before it creates any staging."""
    child = world.run.start(1, "inputs")
    assert child is not None
    assert world.run.fail("placement_test_failure") == "failed"
    with pytest.raises(pl.PlacementError, match="placement_run_over"):
        world.run.import_launch(1)
    assert not world.run.import_root.exists() and world.hands.count("get") == 0


def test_w_census_no_import_runs_while_the_publication_is_open(world: World) -> None:
    """Consult (defect class: an import proceeds on a run whose outcome another exit owns): a child polled while
    the one publication is open must stop typed, never re-import or report an exit status."""
    seen: list[str] = []
    original = world.fleet.publish

    def publish(key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        try:
            pl.RemoteChild(world.run, 1).poll()
        except pl.PlacementError as exc:
            seen.append(exc.code)
        return original(key, channel, sender, recipient, body)

    world.fleet.publish = publish  # type: ignore[method-assign]
    finish(world)
    assert world.run.commit(world.final) == "done"
    assert seen == ["placement_run_over"] and len(world.fleet.messages) == 1


def test_w_census_a_cancel_after_the_last_chunk_still_wins_the_import(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """W08 survivor (defect class: the import's final step trusts a mark read before it): a cancel accepted while
    the receipt is verified, after every chunk arrived, must keep the launch unimported and end the wait cancelled."""
    real = pl.write_boundary.verify

    def verify(*args: object) -> object:
        assert world.run.cancel("client-1") == "cancel_marked"
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(pl.write_boundary, "verify", verify)
    assert finish(world) == -15
    record = world.record()
    assert (record["status"], record["launches"]["1"]["state"]) == ("cancelled", "started")
    assert not world.run.import_root.exists()


def test_w_census_a_run_settled_mid_transfer_stops_the_next_chunk(world: World) -> None:
    """W09 survivor (defect class: a transfer reads only the cancel mark, not that the run is over): a run the
    supervisor settles while the multi-chunk seal transfers must send no further request and end typed."""
    original = world.hands.get
    after: list[tuple[str, int]] = []
    settled: list[str] = []

    def get(h: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
        if settled:
            after.append((name, offset))
        if name == "seal" and not settled:
            settled.append(world.run.fail("placement_watchdog"))
        return original(h, n, name, offset, limit, timeout=timeout)

    world.hands.get = get  # type: ignore[method-assign]
    with pytest.raises(pl.PlacementError, match="placement_run_over"):
        finish(world)
    assert settled == ["failed"] and after == [] and not world.run.import_root.exists()


def test_w_census_no_launch_starts_while_the_publication_is_open(world: World) -> None:
    """W10 survivor (defect class: a new launch on a run whose outcome another exit owns): ``start`` during the
    open publication must send nothing and leave the committed launch as the run's only result."""
    started: list[object] = []
    original = world.fleet.publish

    def publish(key: str, channel: str, sender: str, recipient: str, body: str) -> str:
        started.append(world.run.start(2, "inputs"))
        return original(key, channel, sender, recipient, body)

    world.fleet.publish = publish  # type: ignore[method-assign]
    finish(world)
    assert world.run.commit(world.final) == "done"
    assert started == [None] and world.hands.count("start") == 1 and "2" not in world.record()["launches"]


def test_w_census_a_mark_the_commit_finds_wins_even_over_an_imported_launch(world: World) -> None:
    """M22 retarget (defect class: commit decides on an imported launch without reading the durable mark): a
    cancel mark recorded by any writer must win at the locked commit, with nothing promoted or published."""
    assert finish(world) == 0
    record = world.record()
    record["client_cancel_nonce"] = "client-1"  # a mark that reached the record without this writer's settle
    world.run.path.write_text(json.dumps(record))
    assert world.run.commit(world.final) == "cancelled"
    assert not world.final.exists() and world.fleet.messages == [] and not world.run.import_root.exists()


def test_w_census_a_run_without_a_fleet_request_expires_at_publish_by(tmp_path: Path, clock: FakeClock,
                                                                       settings: pl.PlacementSettings) -> None:
    """M25 retarget (defect class: the publish cutoff applies only to runs with a Fleet request): a run with no
    request past ``publish_by`` must time out at the locked commit, never promote its result."""
    files = outputs()
    del files[pl.DELIVERY_BLOB]
    world = World(tmp_path, clock, settings, pl.FakeProvider(files))
    finish(world)
    clock.t += 3600 + world.settings.import_seconds + 1
    assert world.run.commit(world.final) == "timeout" and not world.final.exists()


@pytest.mark.parametrize("order", ["cancel_after_the_wait", "cancel_after_the_mark_read"])
def test_r1_f1_a_fenced_terminate_records_its_quiet_launch_so_a_later_cancel_settles(
        world: World, order: str) -> None:
    """PR 2224 r1 F1 (defect class: an exit proves a launch quiet but leaves the run open without recording it, so
    a later cancel sees a running launch and settles nothing): after a watchdog terminate ends launch 2, a cancel
    that comes after the wait, or lands while its quiet check is in flight, must settle the run and remove every
    launch's staging, with no second stop."""
    assert finish(world) == 0
    world.provider = pl.FakeProvider(outputs(2), linger=True)
    child = world.run.start(2, "inputs")
    assert child is not None
    child.terminate()
    stops = world.hands.count("stop")
    if order == "cancel_after_the_wait":
        assert child.wait(timeout=3) == -15
        assert world.record()["launches"]["2"]["state"] == "stopped"
        assert world.run.cancel("client-1") == "cancel_marked"
        assert world.hands.count("stop") == stops
    else:
        real = world.run.cancel_marked

        def read_then_cancel() -> bool:
            seen = real()
            if not seen:
                world.run.cancel("client-1")  # lands after the child read no mark, before it records the launch
            return seen

        world.run.cancel_marked = read_then_cancel  # type: ignore[method-assign]
        assert child.wait(timeout=3) == -15
        assert world.record()["launches"]["2"]["state"] == "started"  # the cancel won the lock: no stale write
    assert (world.record()["status"], world.record()["error"]) == ("cancelled", None)
    assert not world.run.import_root.exists()


@pytest.mark.parametrize(("field", "value", "code"), [
    ("rules", None, "binding"),
    ("rules_sha256", "0" * 64, "binding"),
    ("research_role", None, "classification"),
    ("research_task_family", "unknown", "classification"),
    ("research_track", "l2-uk-a1", "language"),
    ("review_profile", "code", "review"),
    ("mode", "read-only", "mode"),
    ("model", "gpt-6.2-sol", "provider"),
    ("agent", "claude", "provider"),
    ("provider", "openrouter", "provider"),
    ("owned_paths", None, "scope"),
    ("owned_paths", ["x.py", "scripts/hooks/new.py"], "security"),
    ("owned_paths", ["x.py", "scripts/curriculum/unit.py"], "content"),
])
def test_peer_short_rules_recheck_effective_request_before_provider_setup(launch, tmp_path, field, value, code):
    """Missing or conflicting wire evidence must fail before peer state or a provider invocation."""

    from lu_machinery.dispatcher import worker
    from lu_machinery.lib import rules_core

    spec, record = launch
    record["owned_paths"] = ["x.py"]
    spec = replace(spec, model="gpt-6.3-astra", options=dict(
        rules="short", rules_sha256=rules_core.SHORT_SHA256, research_role="author",
        research_task_family="code", owned_path=json.dumps(record["owned_paths"])))
    blobs = pl.launch_blobs(spec, record)
    request = json.loads(blobs["spec"])
    target = request if field in request else request["options"]
    if value is None:
        del target[field]
    else:
        target[field] = value
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(pl.PlacementError) as error:
        worker.run_placed_provider(task_id=TASK, run_nonce=NONCE, launch_number=1, worktree=tmp_path / "repo",
                                   run_dir=out, peer_state=tmp_path, blobs={**blobs, "spec": json.dumps(request).encode()})
    assert error.value.code == "short_rules_" + code
    assert not (out / ".task").exists()


def test_peer_seal_without_memory_fields_imports_as_unknown_and_with_memory_imports_exact(
    tmp_path: Path, clock: FakeClock, settings: pl.PlacementSettings,
) -> None:
    """Defect class: older peer seals without memory fields fail import, or malformed memory evidence is accepted."""
    # Older peer seal (memory=None omits the "memory" key) must import cleanly with evidence "unknown".
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    legacy_world = World(legacy_dir, clock, settings, pl.FakeProvider(outputs(), memory=None))
    assert finish(legacy_world) == 0
    assert legacy_world.record()["launches"]["1"]["memory"] == "unknown"

    # New peer seal with memory evidence imports exact validated counters.
    evidence = {"oom_kill": 0, "memory_peak_bytes": 456_789_000, "memory_max_bytes": 8 * 1024**3}
    new_dir = tmp_path / "new"
    new_dir.mkdir()
    new_world = World(new_dir, clock, settings, pl.FakeProvider(outputs(), memory=evidence))
    assert finish(new_world) == 0
    assert new_world.record()["launches"]["1"]["memory"] == evidence

    # Malformed memory evidence in a peer seal is refused as seal_invalid.
    for index, bad_memory in enumerate((
        {"oom_kill": -1, "memory_peak_bytes": 0, "memory_max_bytes": 1},
        {"oom_kill": True, "memory_peak_bytes": 0, "memory_max_bytes": 1},
        {"unexpected": 1},
    )):
        bad_dir = tmp_path / f"bad-{index}"
        bad_dir.mkdir()
        bad_world = World(bad_dir, clock, settings, pl.FakeProvider(outputs(), memory=bad_memory))
        with pytest.raises(pl.PlacementImportRefused, match="seal_invalid"):
            finish(bad_world)


@pytest.mark.parametrize(("tasks", "imported"), [
    (None, True), ({"limit": 4096, "peak": 4096, "refused": 12}, True), ({"limit": 4096, "peak": None, "refused": 0}, True),
    ({"limit": 4096, "peak": 90, "refused": -1}, False), ({"limit": 4096, "peak": 90}, False),
])
def test_a_peers_task_counts_are_imported_exactly_or_refused(tmp_path: Path, clock: FakeClock,
                                                             settings: pl.PlacementSettings, tasks, imported) -> None:
    """Defect class: a peer worker's reached task limit is lost on import, or a malformed count enters the record (#2798)."""
    world = World(tmp_path, clock, settings, pl.FakeProvider(outputs(), tasks=tasks))
    if not imported:
        with pytest.raises(pl.PlacementImportRefused, match="seal_invalid"):
            finish(world)
        return
    assert finish(world) == 0
    assert world.record()["launches"]["1"]["tasks"] == tasks


def test_the_task_record_names_the_task_limit_only_when_it_was_reached() -> None:
    """Defect class: a worker whose own test ran into the limit shows no cause, or every worker shows a warning (#2798)."""
    from lu_machinery.dispatcher import worker

    record: dict = {}
    worker._record_tasks(record, {"limit": 4096, "peak": 90, "refused": 0})
    assert record == {"worker_tasks": {"limit": 4096, "peak": 90, "refused": 0}}
    worker._record_tasks(record, {"limit": 4096, "peak": 4096, "refused": 12})
    assert "limit of 4096" in record["worker_tasks_warning"] and "refused 12" in record["worker_tasks_warning"]


def test_peer_memory_psi_unknown_stale_and_threshold_boundaries_keep_main_usable(
    settings: pl.PlacementSettings,
) -> None:
    """Defect class: peer omitting/unknown/stale/high memory PSI is selected or breaks main or lowers the 30s snapshot limit (#2960)."""
    cls = pl.ClassReserve("review", 1)
    main = _snap("main", mem=2, weight="normal")

    # Peer omitting pressure fields -> pressure_unknown, falls back to main.
    omitted = {"main": main, SERVER: _snap(SERVER, psi_avg10=None, psi_avg60=None, psi_age_s=None)}
    d_omitted = pl.place(settings, task_class=cls, snapshots=lambda: omitted, quarantined=lambda _: False, now=100.0)
    assert d_omitted.server == "main" and d_omitted.refused == {SERVER: "pressure_unknown"}

    # Peer reporting stale pressure (>5s) -> pressure_unknown, while 25s-old snapshot within 30s limit with fresh pressure stays eligible!
    stale_psi = {"main": main, SERVER: _snap(SERVER, at=95.0, psi_avg10=1.0, psi_avg60=1.0, psi_age_s=5.01)}
    d_stale_psi = pl.place(settings, task_class=cls, snapshots=lambda: stale_psi, quarantined=lambda _: False, now=100.0)
    assert d_stale_psi.server == "main" and d_stale_psi.refused == {SERVER: "pressure_unknown"}

    within_30s_snap = {"main": main, SERVER: _snap(SERVER, at=75.0, psi_avg10=20.0, psi_avg60=15.0, psi_age_s=5.0)}
    d_boundary = pl.place(settings, task_class=cls, snapshots=lambda: within_30s_snap, quarantined=lambda _: False, now=100.0)
    assert d_boundary.server == SERVER

    over_30s_snap = {"main": main, SERVER: _snap(SERVER, at=69.0, psi_avg10=0.0, psi_avg60=0.0, psi_age_s=0.0)}
    d_old_snap = pl.place(settings, task_class=cls, snapshots=lambda: over_30s_snap, quarantined=lambda _: False, now=100.0)
    assert d_old_snap.server == "main" and d_old_snap.refused == {SERVER: "snapshot_stale"}

    # Peer above 20.00 avg10 or 15.00 avg60 -> memory_pressure_high, falls back to main (or refuses explicit --server).
    for avg10, avg60 in ((20.01, 15.0), (20.0, 15.01)):
        hot = {"main": main, SERVER: _snap(SERVER, psi_avg10=avg10, psi_avg60=avg60, psi_age_s=0.0)}
        d_hot = pl.place(settings, task_class=cls, snapshots=lambda s=hot: s, quarantined=lambda _: False, now=100.0)
        assert d_hot.server == "main" and d_hot.refused == {SERVER: "memory_pressure_high"}
        with pytest.raises(pl.PlacementError, match=f"{SERVER}: memory_pressure_high"):
            pl.place(settings, task_class=cls, snapshots=lambda s=hot: s, quarantined=lambda _: False, now=100.0, server=SERVER)


def test_fill_peer_first_prefers_eligible_peer_over_roomier_main_and_falls_back_cleanly(
    settings: pl.PlacementSettings,
) -> None:
    """Defect class: roomier main beats an eligible peer with headroom under default placement (#2960)."""
    cls = pl.ClassReserve("review", 2)
    roomy_main = _snap("main", mem=32, weight="normal")

    # Even when main has much more free memory than host-peer (and even at less_often or fit==1.0),
    # default placement (server=None) must prefer host-peer while it has headroom.
    for weight, mem in (("prefer", 4), ("normal", 4), ("less_often", 2)):
        snaps = {"main": roomy_main, "host-peer": _snap("host-peer", mem=mem, weight=weight)}
        decision = pl.place(
            settings, task_class=cls, snapshots=lambda s=snaps: s,
            quarantined=lambda _: False, now=100.0,
        )
        assert decision.server == "host-peer"
        assert decision.reason == "peer preferred"
        assert decision.scores["main"] > decision.scores["host-peer"]

    # Among multiple eligible peers, weight * fit still ranks peers (both beat main).
    two_peers = {
        "main": roomy_main,
        "host-peer": _snap("host-peer", mem=4, weight="normal"),
        "peer-b": _snap("peer-b", mem=8, weight="prefer"),
    }
    multi = pl.place(
        settings, task_class=cls, snapshots=lambda: two_peers,
        quarantined=lambda _: False, now=100.0,
    )
    assert multi.server == "peer-b" and multi.reason == "peer preferred"

    # Fallbacks: full, unreachable (None), high PSI, or missing Sources return main.
    for label, peer_snap, req_sources, expected_refusal in (
        ("full", _snap("host-peer", mem=1, weight="prefer"), False, "does_not_fit"),
        ("unreachable", None, False, "snapshot_missing"),
        ("high_psi", _snap("host-peer", mem=8, psi_avg10=25.0, psi_avg60=5.0), False, "memory_pressure_high"),
        ("no_sources", _snap("host-peer", mem=8), True, "sources_unavailable"),
    ):
        snaps = {"main": roomy_main, "host-peer": peer_snap}
        fallback = pl.place(
            settings, task_class=cls, snapshots=lambda s=snaps: s,
            quarantined=lambda _: False,
            now=100.0, requires_sources=req_sources,
        )
        assert fallback.server == "main", label
        assert fallback.refused == {"host-peer": expected_refusal}, label

    # Explicit --server main still wins without touching peer snapshots.
    explicit_main = pl.place(
        settings, task_class=cls, snapshots=lambda: (_ for _ in ()).throw(AssertionError("read snapshot")),
        quarantined=lambda _: False, now=100.0, server="main",
    )
    assert explicit_main.server == "main" and explicit_main.reason == "--server"


@pytest.mark.parametrize(("snap", "refusal"), [
    (_snap("host-peer", mem=5), None),
    (_snap("host-peer", mem=5, psi_avg10=20.01), "memory_pressure_high"),
    (_snap("host-peer", mem=5, psi_age_s=None), "pressure_unknown"),
    (_snap("host-peer", mem=5, at=69.0), "snapshot_stale"),
    (_snap("host-peer", mem=2), "below_memory_floor"),
    (_snap("host-peer", mem=4), "does_not_fit"),
])
def test_only_measured_memory_and_pressure_decide_capacity(
    settings: pl.PlacementSettings, snap: pl.Snapshot, refusal: str | None,
) -> None:
    """Defect class: dropping the load and count rules also drops a memory, pressure or freshness refusal (#2960)."""
    decision = pl.place(settings, task_class=pl.ClassReserve("review", 2), snapshots=lambda: {"host-peer": snap},
                        quarantined=lambda _: False, now=100.0, min_mem_available_bytes=3)
    assert decision.server == ("host-peer" if refusal is None else "main")
    assert decision.refused == ({} if refusal is None else {"host-peer": refusal})


@pytest.mark.parametrize(("models", "accounts", "refusal"), [
    ({"m-1"}, {"codex:api"}, None),
    ({"m-2"}, {"codex:api"}, "model_missing:m-1"),
    ({"m-1"}, {"codex:sub", "claude:api"}, "account_binding_missing:codex:api"),
    (set(), {"codex:api"}, "model_missing:m-1"),
    (None, {"codex:api"}, "models_unreported"),
    ({"m-1"}, None, "accounts_unreported"),
])
def test_a_server_without_the_tasks_model_or_account_is_never_chosen(
    settings: pl.PlacementSettings, models: set[str] | None, accounts: set[str] | None, refusal: str | None,
) -> None:
    """Defect class: a task is placed on a server that lacks its model or account binding and dies there (#3162)."""
    snap = _snap("host-peer", models=None if models is None else frozenset(models),
                 accounts=None if accounts is None else frozenset(accounts))

    def decide(server: str | None = None) -> pl.Decision:
        return pl.place(settings, task_class=pl.ClassReserve("review", 1), snapshots=lambda: {"host-peer": snap},
                        quarantined=lambda _: False, now=100.0, model="m-1", account="codex:api", server=server)

    if refusal is None:
        assert decide().server == decide("host-peer").server == "host-peer"
        return
    assert decide().server == "main" and decide().refused == {"host-peer": refusal}
    with pytest.raises(pl.PlacementError) as refused:
        decide("host-peer")
    assert str(refused.value) == f"placement_server_ineligible: host-peer: {refusal}"


def test_the_final_message_of_a_placed_read_only_worker_carries_its_page(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a reading done on the second server cannot be found by the page it read."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{TASK}.json").write_text(json.dumps({"task_id": TASK, "page": "bio/oleksa-dovbush"}))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "plane"))
    with AuthorityService(root=tmp_path / "plane") as service:
        service.create_channel("cto")
    message_id = pl.FleetPublisher().publish("key-1", "cto", TASK, "claude-cto", "the reading")
    with AuthorityService(root=tmp_path / "plane") as service:
        assert service.get_message(message_id).provenance["Page"] == "bio/oleksa-dovbush"


@pytest.fixture
def watched_child(world: World, monkeypatch):
    _default_pace(world)
    world.provider = pl.FakeProvider(outputs(), linger=True)
    child = world.run.start(1, "inputs")
    assert child is not None
    watches = []

    def watch(h, n):
        assert (h, n) == (world.h, 1)
        watches.append(pl.LaunchWatch())
        return watches[-1]

    monkeypatch.setattr(world.hands, "watch", watch, raising=False)
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=0)
    return child, watches


def test_watch_wakes_one_check_but_cannot_open_the_import_barrier(world: World, watched_child) -> None:
    """A premature watch reply must neither import a live launch nor cause a storm of early checks."""
    child, watches = watched_child
    assert len(watches) == 1
    watches[0].wake.set()
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=0)
    assert world.hands.count("check") == 2 and world.hands.count("get") == 0
    assert len(watches) == 1 and child.returncode is None
    child.terminate()
    assert watches[0].cancel.is_set()
    assert child.wait(timeout=0) == -15


def test_watch_survives_short_waits_and_wakes_the_verified_import(world: World, watched_child) -> None:
    """A watchdog timeout must leave one watch armed until the launch ends, without delaying import a full interval."""
    child, watches = watched_child
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=0)
    assert len(watches) == 1 and not watches[0].cancel.is_set()
    world.hands.stop(world.h, linger=True)
    watches[0].wake.set()
    assert child.wait(timeout=0) == 0
    assert world.hands.count("check") == 2 and world.hands.count("get") > 0
    assert world.run.commit(world.final) == "done" and world.final.read_bytes() == outputs()["final"]


def test_expired_watch_renews_but_cancel_bypasses_the_replacement(world: World, watched_child) -> None:
    """A long job must retain early notification, and a later cancel must not wait on a pending watch."""
    child, watches = watched_child
    assert len(watches) == 1
    watches[0].expired.set()
    world.clock.t += world.settings.retry_interval_s
    with pytest.raises(subprocess.TimeoutExpired):
        child.wait(timeout=0)
    assert len(watches) == 2 and not watches[1].cancel.is_set()
    assert world.run.cancel("client-1") == "cancel_marked"
    assert child.wait(timeout=0) == -15 and watches[1].cancel.is_set()
    assert world.hands.count("get") == 0 and world.record()["status"] == "cancelled"


def test_lost_import_reply_retries_early_only_once_across_blobs(world: World, clock: FakeClock, monkeypatch) -> None:
    """The first loss must retry promptly at the same offset, with later losses back on the configured pace."""
    settings = _default_pace(world)
    original = world.hands.get
    attempts = []

    def get(h, n, name, offset, limit, *, timeout):
        attempts.append((name, offset, clock.t))
        if name in ("seal", "stdout") and sum(row[0] == name for row in attempts) == 1:
            raise pl.HandsReplyLost("get")
        return original(h, n, name, offset, limit, timeout=timeout)

    monkeypatch.setattr(world.hands, "get", get)
    assert finish(world) == 0
    for name, delay in (("seal", 1.0), ("stdout", settings.retry_interval_s)):
        first, retry = [row for row in attempts if row[0] == name][:2]
        assert retry[1:] == (first[1], first[2] + delay)


def test_stop_wakes_a_blocked_waiter_after_sending_the_stop(world: World, watched_child, monkeypatch) -> None:
    """An early wake races ahead of stop, checks the live unit and makes the waiter pay another stop interval."""
    child, watches = watched_child
    assert len(watches) == 1
    original = world.hands.stop
    observed = []

    def stop(h, *, linger):
        observed.append(watches[0].wake.is_set())
        original(h, linger=linger)

    monkeypatch.setattr(world.hands, "stop", stop)
    child.terminate()
    assert observed == [False] and watches[0].wake.is_set()
    assert child.wait(timeout=0) == -15


@pytest.mark.parametrize(("main_kw", "peer_kw", "origin", "expected_server", "expected_reason", "main_refused"), [
    pytest.param({"load_per_cpu": 0.2, "disk_used_pct": 92.0}, {"load_per_cpu": 0.4}, None, SERVER, "peer preferred", "disk_full", id="main-disk-90-uses-peer"),
    pytest.param({"load_per_cpu": 1.3}, {"load_per_cpu": 0.5}, None, SERVER, "peer preferred", "load_above_aim", id="main-load-above-aim-uses-peer"),
    pytest.param({"load_per_cpu": 0.2, "mem": 1}, {"load_per_cpu": 0.5}, None, SERVER, "peer preferred", "below_memory_floor", id="main-low-memory-uses-peer"),
    pytest.param({"load_per_cpu": 0.2}, {"load_per_cpu": 0.8}, None, "main", "main has more room", None, id="peer-busier-than-main-picks-main"),
    pytest.param({"load_per_cpu": 0.3}, {"load_per_cpu": 0.5}, None, SERVER, "peer preferred", None, id="within-anti-flapping-margin-prefers-peer"),
    pytest.param({"load_per_cpu": 0.2}, {"load_per_cpu": 0.2, "disk_used_pct": 91.0}, None, "main", "main fallback", None, id="peer-disk-full-falls-back-main"),
    pytest.param({"load_per_cpu": 1.3}, {"load_per_cpu": 0.1, "repositories": frozenset({"https://example/machinery"})}, "https://example/infra-private", "main", "main fallback", None, id="infra-private-stays-main-only"),
])
def test_server_choice_balances_by_room_and_keeps_main_only_repos(
    settings: pl.PlacementSettings, main_kw: dict, peer_kw: dict, origin: str | None,
    expected_server: str, expected_reason: str, main_refused: str | None,
) -> None:
    """Defect class (#3584): placement ignores main room/disk/load or sends main-only repos to a peer."""
    cls = pl.ClassReserve("review", 2)
    main = pl.Snapshot("main", 100.0, True, main_kw.get("mem", 16), classes=frozenset({"review"}),
                       memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=0.0,
                       load_per_cpu=main_kw.get("load_per_cpu"), disk_used_pct=main_kw.get("disk_used_pct"))
    peer = pl.Snapshot(SERVER, 100.0, True, peer_kw.get("mem", 16), classes=frozenset({"review"}),
                       memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=0.0,
                       load_per_cpu=peer_kw.get("load_per_cpu"), disk_used_pct=peer_kw.get("disk_used_pct"),
                       repositories=peer_kw.get("repositories"))
    decision = pl.place(
        settings, task_class=cls, snapshots=lambda: {"main": main, SERVER: peer}, quarantined=lambda _: False,
        now=100.0, origin=origin, min_mem_available_bytes=2, max_load_per_cpu=1.0, max_disk_used_pct=90.0,
    )
    assert (decision.server, decision.reason) == (expected_server, expected_reason)
    assert decision.refused.get("main") == main_refused


def test_ten_rapid_starts_in_one_minute_spread_evenly_and_count_on_disk(
    settings: pl.PlacementSettings, tmp_path: Path,
) -> None:
    """Defect class (#3584): burst starts all pile onto one server before 1-minute loadavg rises."""
    import time as time_mod
    from datetime import UTC, datetime

    from lu_machinery.dispatcher import host_admission

    cls = pl.ClassReserve("review", 2)
    counts = {"main": 0, SERVER: 0}
    picks: list[str] = []
    for _ in range(10):
        snaps = {
            name: pl.Snapshot(name, 100.0, True, 16, classes=frozenset({"review"}),
                              memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=0.0,
                              load_per_cpu=0.1, disk_used_pct=40.0, recent_starts=counts[name])
            for name in ("main", SERVER)
        }
        chosen = pl.place(settings, task_class=cls, snapshots=lambda s=snaps: s, quarantined=lambda _: False,
                          now=100.0, min_mem_available_bytes=2, max_load_per_cpu=1.0, max_disk_used_pct=90.0).server
        picks.append(chosen)
        counts[chosen] += 1
    assert counts == {"main": 5, SERVER: 5}
    assert picks[:4] == [SERVER, "main", SERVER, "main"]

    # Verify host_admission._recent_starts_by_server counts only active tasks, skips boundary receipts & FIFOs, and dedupes charges.
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    now_epoch = time_mod.time()
    iso_now = datetime.fromtimestamp(now_epoch, tz=UTC).isoformat()
    (tasks / "t-main.json").write_text(json.dumps({"task_id": "t-main", "status": "running", "server": "main", "created_at": iso_now}))
    (tasks / "t-done.json").write_text(json.dumps({"task_id": "t-done", "status": "done", "server": "main", "created_at": iso_now}))
    (tasks / "t-done.write-boundary.json").write_text(json.dumps({"status": "ran", "created_at": iso_now}))
    os.mkfifo(tasks / "t-fifo.json")
    (tasks / "t-peer.json").write_text(json.dumps({"task_id": "t-peer", "status": "running", "server": SERVER, "created_at": iso_now}))
    state_dir = pl.state_directory(tasks)
    state_dir.mkdir(parents=True, exist_ok=True)
    index = pl.ChargeIndex(state_dir)
    index.open(pl.Charge(SERVER, "t-peer", "a" * 32, "b" * 24, 1, "boot"))
    index.open(pl.Charge(SERVER, "t-peer2", "c" * 32, "d" * 24, 1, "boot"))
    assert host_admission._recent_starts_by_server(tasks, index, now_epoch=now_epoch) == {"main": 1, SERVER: 2}

    # Verify main-queue-order, main-psi-unknown, and main_refusal (pool full) all pick the eligible peer.
    peer_busy = pl.Snapshot(SERVER, 100.0, True, 16, classes=frozenset({"review"}),
                            memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=0.0, load_per_cpu=0.8)
    main_ok = pl.Snapshot("main", 100.0, True, 16, classes=frozenset({"review"}),
                          memory_psi_some_avg10=0.0, memory_psi_some_avg60=0.0, memory_psi_age_s=0.0, load_per_cpu=0.0)
    main_no_psi = pl.Snapshot("main", 100.0, True, 16, classes=frozenset({"review"}), load_per_cpu=0.0)
    d_q = pl.place(settings, task_class=cls, snapshots=lambda: {"main": main_ok, SERVER: peer_busy}, quarantined=lambda _: False,
                   now=100.0, min_mem_available_bytes=2, max_load_per_cpu=1.0, awaited=frozenset({"main"}))
    assert (d_q.server, d_q.refused.get("main")) == (SERVER, "queue_order")
    d_psi = pl.place(settings, task_class=cls, snapshots=lambda: {"main": main_no_psi, SERVER: peer_busy}, quarantined=lambda _: False,
                     now=100.0, min_mem_available_bytes=2, max_load_per_cpu=1.0)
    assert (d_psi.server, d_psi.refused.get("main")) == (SERVER, "pressure_unknown")
    d_pool = pl.place(settings, task_class=cls, snapshots=lambda: {"main": main_ok, SERVER: peer_busy}, quarantined=lambda _: False,
                      now=100.0, min_mem_available_bytes=2, max_load_per_cpu=1.0, main_refusal="worker_memory_pool")
    assert (d_pool.server, d_pool.refused.get("main")) == (SERVER, "worker_memory_pool")


def test_full_trial_peer_age_old_hello_and_live_switch(settings, tmp_path, monkeypatch):
    """Missing or aged peer readings must close only the trial until enforcement is selected."""
    from lu_machinery.orchestration import admission_shadow, dispatch_admission

    monkeypatch.setenv(admission_shadow.DIRECTORY_ENV, str(tmp_path))
    limits = dispatch_admission.load_thresholds({}).server_full
    old = replace(_snap(SERVER), load_per_cpu=0.1)

    def choose(snapshot, policy=limits):
        return pl.place(settings, task_class=pl.ClassReserve("review", 1), snapshots=lambda: {SERVER: snapshot},
                        now=101, quarantined=lambda _: False, max_load_per_cpu=1, server_full_limits=policy)

    assert choose(old).server == SERVER
    fresh = replace(old, cpu_avg10=0, cpu_avg60=0, io_full_avg60=0, sample_age_s=0, load_per_cpu=1.1)
    assert choose(fresh).server == pl.MAIN
    stale = replace(fresh, load_per_cpu=0.1, sample_age_s=4.01)
    assert choose(stale).server == SERVER
    rows = [json.loads(line) for line in (tmp_path / "server-full" / "decisions.jsonl").read_text().splitlines()]
    assert all(r["server"] == "peer" for r in rows)
    assert rows[0]["trial"].startswith("unknown:")
    assert rows[1]["trial"] is None and rows[1]["current"] == "load_above_aim"
    assert rows[2]["trial"] == "age_s"
    active = replace(limits, enforce=True)
    assert choose(fresh, active).server == SERVER
    for bad in (old, stale, replace(fresh, cpu_avg60=31), replace(fresh, free_memory=0)):
        assert choose(bad, active).server == pl.MAIN


def _full_limits():
    from lu_machinery.orchestration import dispatch_admission

    return replace(dispatch_admission.load_thresholds({}).server_full, enforce=True)


def _full_refusal(settings, limits, **readings) -> pl.PlacementError | None:
    """What an explicit start hears from a peer with these ``server_full.Readings``; None: it may start."""
    values = {"load_per_cpu": 0, "cpu_avg10": 0, "cpu_avg60": 0, "io_full_avg60": 0, "memory_avg10": 0, "memory_avg60": 0,
              "age_s": 0, **readings}
    names = {"memory_avg10": "memory_psi_some_avg10", "memory_avg60": "memory_psi_some_avg60", "age_s": "sample_age_s"}
    snap = replace(_snap(SERVER), **{names.get(key, key): value for key, value in values.items()})
    try:
        # The older memory check stands aside, so that every reading reaches the shared rule.
        decision = pl.place(settings, task_class=pl.ClassReserve("review", 1), snapshots=lambda: {SERVER: snap}, now=100,
                            quarantined=lambda _: False, server=SERVER, max_load_per_cpu=1, server_full_limits=limits,
                            memory_psi_max_avg10=100, memory_psi_max_avg60=100, record_trial=False)
    except pl.PlacementError as exc:
        return exc
    assert decision.server == SERVER
    return None


@pytest.mark.parametrize(("field", "value", "word", "reading"), [
    ("load_per_cpu", 1.8, "load_above_aim", "1.8 of 1.5 per processor"),
    ("cpu_avg10", 55.5, "cpu_busy", "55.5 % of 40 %"),
    ("cpu_avg60", 31, "cpu_busy", "31 % of 30 %"),
    ("io_full_avg60", 28, "disk_busy", "28 % of 7 %"),
    ("memory_avg10", 21, "memory_pressure_high", "21 % of 20 %"),
    ("memory_avg60", 16, "memory_pressure_high", "16 % of 15 %"),
])
def test_a_full_server_names_the_reading_that_closed_it(settings, field, value, word, reading) -> None:
    """Defect class: a server closed by its disk, processors or memory reports a load that is not there."""
    refusal = _full_refusal(settings, _full_limits(), **{field: value})
    assert str(refusal) == f"placement_server_ineligible: {SERVER}: {word}"
    assert refusal.reading == reading


def test_an_unknown_reading_shows_no_load_beside_it(settings) -> None:
    """Defect class: a server closed by a missing reading shows the older load gate's numbers as its cause."""
    refusal = _full_refusal(settings, _full_limits(), load_per_cpu=1.2, io_full_avg60=None)
    assert str(refusal) == f"placement_server_ineligible: {SERVER}: pressure_unknown"
    assert refusal.reading is None


def test_every_reader_waits_on_every_word_for_an_excessive_reading(settings) -> None:
    """Defect class: a reading gets a word that one reader does not know, which then counts a waiting job as failed."""
    from lu_machinery.dispatcher import queue
    from lu_machinery.ops import tool_readiness
    from lu_machinery.orchestration import dispatch_admission, server_full

    limits = _full_limits()
    for field in server_full.Readings._fields:
        unknown = _full_refusal(settings, limits, **{field: None})
        assert queue._can_wait(unknown), field
        if field == "age_s":
            continue
        refusal = _full_refusal(settings, limits, **{field: getattr(limits, field) + 1})
        [word] = queue._limits(refusal)
        assert field in pl.FULL_WORDS and queue._can_wait(refusal), field
        assert dispatch_admission.is_transient_admission_deferral(
            never_started_reason="admission_capacity", detail=str(refusal)), field
        assert tool_readiness._held_cause(f"dispatcher: {refusal}") == word, field


def test_the_words_change_no_start(settings) -> None:
    """Defect class: naming the reading opens a closed server or closes an open one."""
    from itertools import product

    from lu_machinery.orchestration import server_full

    limits = _full_limits()
    fields = server_full.Readings._fields
    for values in product(*((0, getattr(limits, field), getattr(limits, field) + 0.01, None) for field in fields)):
        if None in values[4:]:
            continue  # the older memory check answers for these
        sample = dict(zip(fields, values, strict=True))
        closed = server_full.closed_by(server_full.Readings(*values), limits)
        assert (_full_refusal(settings, limits, **sample) is None) == (closed is None), sample


@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("agy", [False, True])
def test_peer_excludes_virtualenv_before_budgets_and_delivers_every_other_file(world, tmp_path, quiet, agy, monkeypatch):
    """A structured reply must protect the named file even if AGY emits a separate preamble."""
    out = tmp_path / "out"
    source = out / ".task" / f"{TASK}.artifacts"
    env = source / "tmp/runner"
    env.mkdir(parents=True)
    (env / "pyvenv.cfg").write_bytes(b"env")
    (env / "python").symlink_to(tmp_path)
    expected = {"venv/report": b"data", "proof.whl": b"wheel", "résumé/node_modules/file": b"answer"}
    for path, data in expected.items():
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_bytes(data)
    if quiet:
        assert finish(world) == 0
    answer = {"body": "See\nrésumé/node_modules/file"}
    if agy:
        (source.parent / "task.json").write_text(json.dumps({"agent": "agy", "options": {"output_schema_path": "schema"}}))
        result = {"status": "SUCCESS", "response": "preamble" if quiet else "",
                  "structured_output": {"payload": answer, "changes": "none"}}
        (out / "stdout").write_text(json.dumps({"event": "init", "model": "gemini-4-neon-high"}) + "\n"
                                    + json.dumps({"event": "result", "result": result}))
    else:
        final = out / pl.DELIVERY_BLOB if quiet else source.parent / "final"
        final.write_text(json.dumps(answer))
    stage = tmp_path / "artifacts" if quiet else out
    stage.mkdir(exist_ok=True)
    monkeypatch.setattr(pl.PlacementSettings, "import_budget_bytes", sum(map(len, expected.values())))
    pl.export_artifacts(source, stage, collect=quiet)
    exported = {p.name: p.read_bytes() for p in stage.glob("artifact-*")}
    assert b"env" not in exported.values()
    if (stage / "test-artifacts").exists():
        exported["test-artifacts"] = (stage / "test-artifacts").read_bytes()
    world.provider.files.update(exported)
    if not quiet:
        assert finish(world) == 0
        assert world.run.commit(world.final) == "done"
    summary = world.run.collect_artifacts()
    assert summary["state"] == "promoted" and summary["count"] == len(expected)
    root = world.state / summary.get("path", f"{TASK}.artifacts")
    assert {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} == expected
    assert (env / "python").is_symlink()
    assert summary["test_artifacts"] == {"folders": 1, "bytes": 3 + len(os.fsencode(tmp_path))}


@pytest.mark.parametrize("agent", pl.providers.PROVIDERS)
def test_final_turn_references_survive_even_when_final_file_is_only_the_last_paragraph(agent, tmp_path):
    from tests.dispatcher.test_providers_c import GROK_FIXTURES, _split_reply_stream

    note = "See run/node_modules/proof"
    final = "Done" if agent == "codex" else None
    if agent in {"codex", "claude", "cursor"}:
        stdout = _split_reply_stream(agent, [note, "Done"])
    elif agent == "agy":
        stdout = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": note}})
    elif agent == "grok":
        stdout = (GROK_FIXTURES / "streaming-messages-multi.jsonl").read_text().replace("The word is pinecone.", note)
    elif agent == "muse":
        stdout = json.dumps({"payload_type": "run.terminal.completed", "payload": {"text": note}})
    elif agent == "opencode":
        stdout = json.dumps({"type": "text", "part": {"text": note}}) + '\n{"type":"step_finish","part":{"reason":"stop"}}'
    else:
        pytest.fail(f"missing answer fixture for {agent}")
    reply = pl.providers.load(agent).parse(stdout, "", 0, final)
    assert not reply.error and pl.scratch.TestArtifacts(pl.scratch.reference_text(reply.text)).named("run/node_modules")
    if agent in pl.PLACED_AGENTS:
        source = tmp_path / ".task" / f"{TASK}.artifacts"
        proof = source / "run/node_modules/proof"
        proof.parent.mkdir(parents=True)
        proof.write_bytes(b"named")
        (source.parent / "task.json").write_text(json.dumps({"agent": agent}))
        (tmp_path / "stdout").write_text(stdout)
        if final:
            (source.parent / "final").write_text(final)
        pl.export_artifacts(source, tmp_path)
        assert (tmp_path / "artifact-0").read_bytes() == b"named"

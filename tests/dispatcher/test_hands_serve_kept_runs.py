"""Reconcile against the real peer verbs with only the SSH transport replaced."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import placement as pl
from lu_machinery.dispatcher import worker
from lu_machinery.dispatcher.hands_ssh import SshHands
from lu_machinery.orchestration import dead_worker_state
from lu_machinery.orchestration import scheduled_worktree_cleanup as cleanup
from tests.dispatcher.test_hands_ssh import LOOPBACK, NONCE, SERVER, TASK, H, PeerHost


@pytest.mark.parametrize("permanent", [False, True])
def test_kept_copy_survives_lost_retain_reply_and_retries_or_alerts_once(tmp_path, monkeypatch, permanent):
    peer = PeerHost(tmp_path / "peer", monkeypatch)
    assert peer.launch(1, inputs={})["ok"]
    launch = peer.host.launch_dir(H, 1)
    source = launch / "out" / ".task" / f"{TASK}.artifacts"
    source.mkdir(parents=True)
    (source / "notes").write_bytes(b"only copy")
    (launch / "audit-before").write_text(json.dumps({"head": peer.head}))
    (peer.host.run_dir(H) / "checkout" / "draft").write_text("unfinished")
    assert peer.call("stop", h=H, linger=False)[0]["ok"]
    (launch / "seal").write_text("{}")
    hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer", identity_file="/k", known_hosts_file="/h",
                     bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")
    attempts, lost = [], []
    now = 1000000
    monkeypatch.setattr(pl, "time", Mock(time=lambda: now))
    monkeypatch.setattr(worker.change_audit, "_alert", Mock())

    def call(verb, fields=None, **kwargs):
        header, data = peer.call(verb, **(fields or {}))
        if not header["ok"]:
            raise pl.HandsRefused(header["code"])
        if verb in ("retain", "release") and verb not in lost:
            lost.append(verb)
            raise pl.HandsReplyLost(verb)
        if verb == "get" and fields["name"] == "artifact-0":
            attempts.append(now)
            if permanent or len(attempts) <= 2:
                data = b"corrupted"
        return header, data

    monkeypatch.setattr(hands, "_call", call)
    tasks = tmp_path / "tasks"
    state = pl.state_directory(tasks)
    state.mkdir(parents=True)
    index = pl.ChargeIndex(state)
    index.open(pl.Charge(SERVER, TASK, NONCE, H, 1, "start"))
    settings = pl.PlacementSettings(enabled=True, import_free_floor_bytes=0, retry_interval_s=7)
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda: pl.PlacementConfiguration(settings))
    run = pl.PlacementRun.create(state, task_record={}, task_id=TASK, nonce=NONCE, server=SERVER,
                                 mode="read-only" if permanent else "workspace-write",
                                 hard_deadline=None, hands=hands, settings=settings)
    with run._locked() as record:
        record.update(current_launch=1, status="done")

    def reconcile():
        worker.reconcile_placement(tasks, hands, settings, settled_run=(TASK, NONCE))

    reconcile()
    kept = peer.host.root / "trash" / H
    assert (kept / source.relative_to(peer.host.run_dir(H)) / "notes").read_bytes() == b"only copy"
    assert (kept / "run.json").exists() and (kept / "launches/1/seal").exists()
    assert not (kept / "checkout").exists()
    assert (kept / "launches/1/recovery/recovery-bundle").is_file()
    assert peer.call("get", h=H, n=1, name="seal", offset=0, limit=500)[0]["code"] == "released"
    missing = run.path.rename(run.path.with_suffix(".missing"))
    reconcile()
    assert kept.exists()
    missing.rename(run.path)
    assert not index.count(SERVER) and len(attempts) == 1
    now += 7
    worker.reconcile_placement(tasks, hands, settings)
    assert len(attempts) == 1 and kept.exists()  # a start leaves even a due retry for settlement
    staged = run.path.with_name(run.path.name.removesuffix(".placement.json") + ".collect")
    with ThreadPoolExecutor(max_workers=1) as pool, pl.task_state_lock(staged):
        pool.submit(worker.reconcile_placement, tasks, hands, settings,
                    settled_run=("next", NONCE)).result(timeout=2)
        assert len(attempts) == 1 and kept.exists()
    reconcile()
    assert len(attempts) == 2 and kept.exists()
    assert (tasks / run.read()["recovery_bundle"]["path"]).is_file()
    now += 7
    reconcile()
    assert len(attempts) == 2
    now += 7
    reconcile()
    assert len(attempts) == 3
    if not permanent:
        assert not kept.exists()
        assert (tasks / run.read()["artifacts"]["path"] / "notes").read_bytes() == b"only copy"
        now += 28
        reconcile()
        assert cleanup.kept_runs_report(tasks, apply=False, now=now)["count"] == 0
        return
    owner = cleanup.disk_watermark_alert
    monkeypatch.setattr(owner, "resolve_hygiene_owner", lambda _: owner.OwnerRoute("active", True))
    publish = Mock()
    monkeypatch.setattr(owner, "fleet_comms_publisher", lambda _: publish)
    report = cleanup.kept_runs_report(tasks, apply=True, now=now)
    assert report["count"] == 1 and report["gb"] > 0 and not publish.called
    assert cleanup.build_public_summary({"kept_runs": report})["kept_runs"] == report
    for _ in range(2):
        cleanup.kept_runs_report(tasks, apply=True, now=now + 86400)
    assert publish.call_count == 1 and kept.exists()
    body, _, recipients = publish.call_args.args
    assert TASK in body and "digest_mismatch" in body and "bytes" in body and recipients == ("active",)


class LeftRun:
    """A quiet run of another task whose supervisor is gone before its one artifact file was copied."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        # The charge's creator is dead, whatever PID namespace the tests run in.
        monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _record: False)
        manifest = [{"path": "notes", "size": 5, "sha256": hashlib.sha256(b"proof").hexdigest()}]
        provider = pl.FakeProvider({pl.ARTIFACT_MANIFEST: json.dumps(manifest).encode(), "artifact-0": b"proof"})
        self.tasks = tmp_path / "tasks"
        state = pl.state_directory(self.tasks)
        state.mkdir(parents=True)
        self.hands = pl.InProcessHands(SERVER, provider=lambda *_: provider)
        self.settings = pl.PlacementSettings(enabled=True, import_free_floor_bytes=1)
        self.index = pl.ChargeIndex(state)
        self.index.open(pl.Charge(SERVER, TASK, NONCE, H, 1, "start"))
        self.hands.add_run(TASK, NONCE)
        self.run = pl.PlacementRun.create(state, task_record={}, task_id=TASK, nonce=NONCE, server=SERVER,
                                          mode="read-only", hard_deadline=None, hands=self.hands, settings=self.settings,
                                          result_root=self.tasks)
        with self.run._locked() as record:
            record["prepared"] = {"head": "a" * 40, "base": "a" * 40}
        assert self.run.start(1, "inputs") is not None
        with self.run._locked() as record:
            record["status"] = "done"

    def start_of_another_task(self) -> None:
        worker.reconcile_placement(self.tasks, self.hands, self.settings)

    def on_main(self) -> bytes:
        return (self.tasks / self.run.read()["artifacts"]["path"] / "notes").read_bytes()


@pytest.mark.parametrize("suffix", [".collect", ".recover"])
def test_settlement_finishes_while_another_runs_copy_is_busy(tmp_path, monkeypatch, suffix):
    """A busy collector used to stall the whole server's settlement until it let go."""
    left = LeftRun(tmp_path, monkeypatch)
    if suffix == ".recover":
        left.run.collect_artifacts()
        with left.run._locked() as record:
            record.update(mode="workspace-write", status="failed")
            record["launches"]["1"]["change_capture"] = {"dirty": []}
    before = left.run.read()
    task = "next"
    h = left.hands.add_run(task, NONCE)
    left.index.open(pl.Charge(SERVER, task, NONCE, h, 1, "start"))
    current = pl.PlacementRun.create(left.run.path.parent, task_record={}, task_id=task, nonce=NONCE,
                                     server=SERVER, mode="workspace-write", hard_deadline=None,
                                     hands=left.hands, settings=left.settings, result_root=left.tasks)
    with current._locked() as record:
        record["prepared"] = before["prepared"]
    provider = pl.FakeProvider({"final": b"answer"})
    left.hands.provider = lambda *_: provider
    child = current.start(1, "inputs")
    assert child is not None and child.wait(timeout=5) == 0
    answer = left.tasks / "answer"
    assert current.commit(answer) == "done"
    provider.files.update(left.hands.runs[H].units[1].provider.files)

    def settle():
        worker.reconcile_placement(left.tasks, left.hands, left.settings, settled_run=(task, NONCE))

    staged = left.run.path.with_name(left.run.path.name.removesuffix(".placement.json") + suffix)
    with ThreadPoolExecutor(max_workers=1) as pool, pl.task_state_lock(staged):
        pool.submit(settle).result(timeout=2)
        assert left.hands.tombstones == {h} and answer.read_bytes() == b"answer"
        assert (left.tasks / current.read()["artifacts"]["path"] / "notes").read_bytes() == b"proof"
        assert left.index.lookup(SERVER, TASK, NONCE) and left.run.read() == before
    settle()
    assert left.on_main() == b"proof" and left.hands.tombstones == {h, H}
    assert not left.index.count(SERVER)
    if suffix == ".recover":
        assert left.run.read()["recovery_checked"]


@pytest.mark.parametrize("suffix", [".collect", ".recover"])
def test_a_start_skips_a_busy_copy_then_releases_the_completed_run(tmp_path, monkeypatch, suffix):
    """A start waited indefinitely even if the copier had already recorded its result."""
    left = LeftRun(tmp_path, monkeypatch)
    left.run.collect_artifacts()
    assert left.on_main() == b"proof"
    other = "next-unused"
    h = left.hands.add_run(other, NONCE)
    left.index.open(pl.Charge(SERVER, other, NONCE, h, 1, "start"))
    pl.PlacementRun.create(left.run.path.parent, task_record={}, task_id=other, nonce=NONCE, server=SERVER,
                           mode="read-only", hard_deadline=None, hands=left.hands, settings=left.settings)
    staged = left.run.path.with_name(left.run.path.name.removesuffix(".placement.json") + suffix)
    with ThreadPoolExecutor(max_workers=1) as pool, pl.task_state_lock(staged):
        pool.submit(left.start_of_another_task).result(timeout=2)
        assert left.index.lookup(SERVER, TASK, NONCE) and left.hands.tombstones == {h}
    left.start_of_another_task()
    assert not left.index.count(SERVER) and left.hands.tombstones == {H, h}


@pytest.mark.parametrize("missing", ["artifacts", "recovery"])
def test_a_start_leaves_missing_files_for_the_next_settlement(tmp_path, monkeypatch, missing):
    """With a free lock the start itself used to fetch the previous run's files."""
    left = LeftRun(tmp_path, monkeypatch)
    if missing == "recovery":
        left.run.collect_artifacts()
        with left.run._locked() as record:
            record.update(mode="workspace-write", status="failed")
            record["launches"]["1"]["change_capture"] = {"dirty": []}
    reads = left.hands.count("get")
    before = left.run.read()
    left.start_of_another_task()
    assert left.hands.count("get") == reads and not left.hands.count("release")
    assert left.index.count(SERVER) == 1 and left.run.read() == before
    worker.reconcile_placement(left.tasks, left.hands, left.settings, settled_run=("next", "b" * 32))
    assert left.on_main() == b"proof" and not left.index.count(SERVER)


def test_a_start_defers_release_if_retention_replaces_the_copy_lock(tmp_path, monkeypatch):
    """The acquired inode may no longer be the collector's lock by the time the start checks it."""
    left = LeftRun(tmp_path, monkeypatch)
    left.run.collect_artifacts()
    lock = next(left.run.path.parent.glob("*.collect.lock"))
    retired = lock.with_suffix(".old")
    flock = pl.fcntl.flock

    def retire(fd, operation):
        flock(fd, operation)
        if not retired.exists():
            lock.rename(retired)
            lock.touch()

    monkeypatch.setattr(pl.fcntl, "flock", retire)
    left.start_of_another_task()
    assert retired.exists() and left.index.count(SERVER) == 1 and not left.hands.count("release")

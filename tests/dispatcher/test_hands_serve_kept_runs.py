"""Reconcile against the real peer verbs with only the SSH transport replaced."""

import fcntl
import hashlib
import json
import sys
import time
from pathlib import Path
from threading import Event, Thread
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
        worker.reconcile_placement(tasks, hands, settings, settled_run=(TASK, NONCE), others=True)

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
    assert len(attempts) == 1  # due, but a start leaves the transfer to a pass that nobody waits for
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

    def start_of_another_task(self) -> None:
        worker.reconcile_placement(self.tasks, self.hands, self.settings)

    def on_main(self) -> bytes:
        return (self.tasks / self.run.read()["artifacts"]["path"] / "notes").read_bytes()


def test_a_start_passes_while_another_process_copies_a_run(tmp_path, monkeypatch):
    """Defect class (#4015): every start waited, without a limit, for the lock of a copy that ran for minutes."""
    left = LeftRun(tmp_path, monkeypatch)
    copying, finish, passed = Event(), Event(), Event()
    get = left.hands.get

    def slow_get(h, n, name, *args, **kwargs):
        if name == "artifact-0":
            copying.set()
            assert finish.wait(60)
        return get(h, n, name, *args, **kwargs)

    monkeypatch.setattr(left.hands, "get", slow_get)
    copier = Thread(target=left.run.collect_artifacts, daemon=True)
    start = Thread(target=lambda: (left.start_of_another_task(), passed.set()), daemon=True)
    copier.start()
    try:
        assert copying.wait(60)
        start.start()
        assert passed.wait(10), "the start waits for the copy"
        assert left.index.count(SERVER) == 1 and not left.hands.count("release")  # the only copy stays on the peer
    finally:
        finish.set()
        copier.join(60)
    assert left.on_main() == b"proof"
    left.start_of_another_task()  # the files are here: a start frees the slot itself
    assert not left.index.count(SERVER) and left.hands.count("release") == 1


def test_a_start_never_copies_the_files_of_another_run(tmp_path, monkeypatch):
    """Defect class (#4015): with the lock free, the start itself became the copier and ended with no answer."""
    left = LeftRun(tmp_path, monkeypatch)
    left.start_of_another_task()
    assert not left.hands.count("get") and not left.hands.count("release") and left.index.count(SERVER) == 1
    worker.reconcile_placement(left.tasks, left.hands, left.settings, others=True)
    assert left.on_main() == b"proof" and not left.index.count(SERVER)


def test_a_retired_lock_file_never_admits_a_second_copier(tmp_path, monkeypatch):
    """Defect class (#8659): retention replaced the lock file between open and lock, and two copies ran at once."""
    left = LeftRun(tmp_path, monkeypatch)
    flock = pl.fcntl.flock

    def retire(fd, operation):
        flock(fd, operation)
        for lock in pl.state_directory(left.tasks).glob("*.collect.lock"):
            lock.unlink()

    monkeypatch.setattr(pl.fcntl, "flock", retire)
    with pytest.raises(pl.CopyPending):
        left.run.collect_artifacts()
    assert not left.hands.count("get")


def test_a_start_does_not_copy_a_run_that_another_process_retains_meanwhile(tmp_path, monkeypatch):
    """Defect class (#4015): the start asked whether files were left to copy, then acted on a newer state."""
    left = LeftRun(tmp_path, monkeypatch)
    with left.run._locked() as record:
        record["artifacts"] = {"state": "kept", "error": "placement_import_refused:import_deadline",
                               "server": SERVER, "run": H}
    charge = left.index._path(SERVER, TASK, NONCE)
    lock = pl.PlacementRun._copy_lock

    def retained_first(run, staged):
        if charge.exists():  # the other process journals the retention and closes the charge just before
            charge.rename(charge.with_suffix(".kept"))
        return lock(run, staged)

    monkeypatch.setattr(pl.PlacementRun, "_copy_lock", retained_first)
    left.start_of_another_task()
    assert charge.with_suffix(".kept").exists() and not left.hands.count("get")


def test_a_start_passes_while_the_peer_holds_its_own_lock(tmp_path, monkeypatch):
    """Defect class (#4015): the peer prepares a copy under its host lock, and the start waited for its answer."""
    peer = PeerHost(tmp_path / "peer", monkeypatch)
    left = LeftRun(tmp_path, monkeypatch)
    ssh = tmp_path / "ssh"  # the peer's real program and lock, without the network
    ssh.write_text(f"""#!{sys.executable} -I
import os, sys
os.environ["SSH_ORIGINAL_COMMAND"] = sys.argv[-1]
os.execv(sys.executable, [sys.executable, "-I", "-m", "lu_machinery.dispatcher.hands_serve",
                          "--settings", {str(peer.settings_path)!r}])
""")
    ssh.chmod(0o700)
    left.hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer", identity_file="/k", known_hosts_file="/h",
                          bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8", ssh=ssh)
    left.settings = pl.PlacementSettings(enabled=True, start_reconcile_s=1.0)
    with (peer.host.root / "lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        begun = time.monotonic()
        left.start_of_another_task()
        assert time.monotonic() - begun < 10  # the peer itself gives up after 30 s
    assert left.index.count(SERVER) == 1 and not left.index.quarantined(SERVER)  # busy is not broken
    assert left.hands.list() == {}  # the same request is answered once the lock is free

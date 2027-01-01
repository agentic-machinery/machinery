"""Reconcile against the real peer verbs with only the SSH transport replaced."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import git, host_admission, worker
from lu_machinery.dispatcher import placement as pl
from lu_machinery.dispatcher.hands_ssh import SshHands
from lu_machinery.hygiene import disk_census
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
        if verb == "artifacts":
            raise pl.HandsRefused("verb_unknown")  # old peer, including after retention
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
        self.run = self.finished(TASK)

    def finished(self, task: str) -> pl.PlacementRun:
        h = self.hands.add_run(task, NONCE)
        self.index.open(pl.Charge(SERVER, task, NONCE, h, 1, "start"))
        run = pl.PlacementRun.create(self.index.durable_root, task_record={}, task_id=task, nonce=NONCE,
                                     server=SERVER, mode="read-only", hard_deadline=None, hands=self.hands,
                                     settings=self.settings, result_root=self.tasks)
        with run._locked() as record:
            record["prepared"] = {"head": "a" * 40, "base": "a" * 40}
        assert run.start(1, "inputs") is not None
        with run._locked() as record:
            record["status"] = "done"
        return run

    def start_of_another_task(self) -> None:
        worker.reconcile_placement(self.tasks, self.hands, self.settings)

    def on_main(self) -> bytes:
        return (self.tasks / self.run.read()["artifacts"]["path"] / "notes").read_bytes()


@pytest.mark.parametrize("damaged", ["charge", "task", "settings", "placement", "charge identity"])
def test_damaged_record_keeps_only_its_run_and_sends_one_copy_alert(tmp_path, monkeypatch, damaged):
    """One unreadable record must neither strand the next run nor make its own run a stray."""
    from lu_machinery.fleet_comms import authority

    left = LeftRun(tmp_path, monkeypatch)
    later = left.finished("next")
    plane = tmp_path / "plane"
    monkeypatch.setattr(authority, "open_authority_service", lambda: authority.AuthorityService(root=plane))
    task = left.tasks / f"{TASK}.json"
    settings = tmp_path / "override.json"
    if damaged == "settings":
        task.write_text(json.dumps(dict(task_id=TASK, run_nonce=NONCE, status="done", placement={"server": SERVER},
                                        placement_settings_file=str(settings))))
    charge = left.index._path(SERVER, TASK, NONCE)
    broken = {"task": task, "settings": settings, "placement": left.run.path}.get(damaged, charge)
    if damaged == "charge identity":
        broken.write_text(json.dumps({**json.loads(charge.read_text()), "h": pl.run_hash("next", NONCE)}))
    else:
        broken.write_text("{")
    original = {path: path.read_bytes() for path in (broken, charge)}

    def settle():
        worker.reconcile_placement(left.tasks, left.hands, left.settings, settled_run=("next", NONCE))

    settle()
    assert (left.tasks / later.read()["artifacts"]["path"] / "notes").read_bytes() == b"proof"
    assert left.hands.tombstones == {pl.run_hash("next", NONCE)}
    settle()
    assert left.index.count(SERVER) == 1 and all(path.read_bytes() == data for path, data in original.items())
    assert left.hands.runs[H].units[1].provider.files["artifact-0"] == b"proof"
    assert not left.hands.runs[H].fence and not left.index.quarantined(SERVER)
    with authority.AuthorityService(root=plane) as service:
        [mail] = service.claim_deliveries(authority.DURABLE_CTO_RECIPIENT, "test", lease_seconds=60, max_attempts=3)
        body = service.read_message_body(mail.delivery.message_id)
        reason = {"task": "task_record_invalid", "settings": "placement_settings_invalid",
                  "placement": "placement_record_invalid"}.get(damaged, "placement_charge_invalid")
        assert TASK in body and reason in body


def test_a_damaged_charge_occupies_one_slot_without_blocking_a_spare(tmp_path, monkeypatch):
    left = LeftRun(tmp_path, monkeypatch)
    left.index._path(SERVER, TASK, NONCE).write_text("{")
    left.start_of_another_task()
    opened = left.index._path(SERVER, TASK, NONCE).stat().st_mtime
    assert host_admission._recent_starts_by_server(left.tasks, left.index, now_epoch=opened) == {SERVER: 1}
    held = Mock()
    with pytest.raises(pl.PeerSlotLost):
        pl.reserve_slot(left.tasks, SERVER, 1, "next", NONCE, held)
    held.assert_not_called()
    pl.reserve_slot(left.tasks, SERVER, 2, "next", NONCE, held)
    held.assert_called_once_with()
    assert left.index.count(SERVER) == 2 and H in left.hands.runs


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


class Transfer:
    """The real request parser, peer and SSH client with an in-memory pipe in place of ssh."""

    def __init__(self, tmp_path, monkeypatch, peer="peer"):
        import io

        from lu_machinery.dispatcher import hands_serve, hands_ssh
        from tests.dispatcher.test_hands_ssh import _BARE_SPEC, _bare_host

        self.peer = _bare_host(tmp_path / peer, monkeypatch)
        self.peer.prepare(H, TASK, NONCE, _BARE_SPEC)
        self.launch = self.peer.launch_dir(H, 1)
        self.source = self.launch / "out" / ".task" / f"{TASK}.artifacts"
        self.source.mkdir(parents=True)
        self.calls = []
        self.old = False
        self.cut = None
        self.during = lambda: None
        self.hands = SshHands(SERVER, address=LOOPBACK, host_key_alias="peer", identity_file="/k", known_hosts_file="/h",
                              bind_address=LOOPBACK, private_network_subnet_cidr="127.0.0.0/8")

        def transport(argv, stdin, timeout, limit, *, on_data=None):
            request = json.loads(argv[-1])
            self.calls.append(request)
            if self.old and request["verb"] == "artifacts":
                return 0, b'{"ok":false,"code":"verb_unknown"}\n', True

            class Pipe(io.BytesIO):
                def write(pipe, block):
                    if on_data and pipe.tell() and block:
                        self.during()
                        if self.cut is not None:
                            on_data(block[:self.cut])
                            self.cut -= len(block)
                            if self.cut <= 0:
                                self.cut = None
                                raise pl.HandsReplyLost("artifacts")
                        else:
                            on_data(block)
                        return len(block)
                    return super().write(block)

            out = Pipe()
            code = hands_serve.serve(self.peer, argv[-1], io.BytesIO(stdin), out)
            return code, out.getvalue(), True

        monkeypatch.setattr(hands_ssh, "_run", transport)
        self.tasks = tmp_path / "tasks"
        state = pl.state_directory(self.tasks)
        state.mkdir(parents=True)
        self.settings = pl.PlacementSettings(enabled=True, import_free_floor_bytes=1)
        self.run = pl.PlacementRun.create(state, task_record={}, task_id=TASK, nonce=NONCE, server=SERVER,
                                          mode="read-only", hard_deadline=None, hands=self.hands, settings=self.settings,
                                          result_root=self.tasks)
        with self.run._locked() as record:
            record.update(current_launch=1, status="cancelled")
        self.target = self.tasks / f"{TASK}.artifacts" / f"placed-{NONCE}"


def test_thousand_artifacts_in_one_stream(tmp_path, monkeypatch):
    """The old collector opened an SSH connection per file, including for a cancelled review."""
    import time

    data = b"evidence\0" * 4111 + b"!"
    for old in (True, False):
        transfer = Transfer(tmp_path / ("legacy" if old else "stream"), monkeypatch)
        for i in range(1000):
            (transfer.source / str(i)).write_bytes(data)
        transfer.old = old
        started = time.monotonic()
        result = transfer.run.collect_artifacts()
        elapsed = time.monotonic() - started
        assert result["state"] == "promoted" and result["bytes"] == 37_000_000
        assert all((transfer.target / str(i)).read_bytes() == data for i in range(1000))
        print("legacy" if old else "stream", len(transfer.calls), elapsed)
        if old:
            assert sum(c["verb"] == "get" for c in transfer.calls) >= 1000
        else:
            assert len(transfer.calls) <= 3 and elapsed < 15


def test_cut_stream_resumes_only_missing_files(tmp_path, monkeypatch):
    """Even a clean EOF in a file must never install the prefix or fetch verified files again."""
    transfer = Transfer(tmp_path, monkeypatch)
    for name in ("a", "b", "c"):
        (transfer.source / name).write_bytes(name.encode() * 5)
    transfer.cut = 23  # one 8-byte length and 5 bytes, then the next length and two bytes
    with pytest.raises(pl.HandsReplyLost):
        transfer.run.collect_artifacts()
    assert not transfer.target.exists() and "artifacts" not in transfer.run.read()
    (transfer.launch / "artifacts/artifact-0").unlink()
    assert transfer.run.collect_artifacts()["state"] == "promoted"
    assert {p.name: p.read_bytes() for p in transfer.target.iterdir()} == {c: c.encode() * 5 for c in "abc"}


@pytest.mark.parametrize("reason", ["digest", "escape", "disk", "link"])
def test_stream_never_installs_a_bad_tree(tmp_path, monkeypatch, reason):
    """An untrusted export or a disk refusal must leave the original on the peer."""
    transfer = Transfer(tmp_path, monkeypatch)
    (transfer.source / "good").write_bytes(b"right")
    exported = transfer.peer._exported_artifacts(H, transfer.launch)
    if reason == "digest":
        (exported / "artifact-0").write_bytes(b"wrong")
    elif reason == "link":
        (tmp_path / "link").hardlink_to(exported / "artifact-0")
    elif reason == "escape":
        manifest = exported / pl.ARTIFACT_MANIFEST
        manifest.write_bytes(manifest.read_bytes().replace(b"good", b"../escape"))
    else:
        monkeypatch.setattr(pl.shutil, "disk_usage", lambda _: Mock(free=0))
    assert transfer.run.collect_artifacts()["state"] == "kept"
    assert not transfer.target.exists() and not (transfer.target.parent / "escape").exists()
    assert (transfer.source / "good").read_bytes() == b"right"
    if reason == "digest":
        assert any(c["verb"] == "artifacts" for c in transfer.calls)
    if reason in {"escape", "disk"}:
        assert not any(c.get("selected") or c.get("name") == "artifact-0" for c in transfer.calls)


@pytest.mark.parametrize("bound", ["count", "bytes"])
def test_over_limit_copy_waits_for_explicit_fetch(tmp_path, monkeypatch, bound):
    """Unusually large trees must remain recoverable without an unbounded automatic transfer."""
    transfer = Transfer(tmp_path, monkeypatch)
    count = 1201 if bound == "count" else 1
    size = 1 if bound == "count" else 64 * 1024**2 + 1
    for i in range(count):
        with (transfer.source / str(i)).open("wb") as stream:
            stream.truncate(size)
    result = transfer.run.collect_artifacts()
    assert result["state"] == "kept" and result["run"] == H and result["server"] == SERVER
    assert (result["count"], result["bytes"]) == (count, count * size)
    assert not transfer.target.exists()
    calls = len(transfer.calls)
    assert transfer.run.collect_artifacts() == result and len(transfer.calls) == calls
    monkeypatch.setenv("LU_TASKS_DIR", str(transfer.tasks))
    path = transfer.tasks / f"{TASK}.json"
    path.write_text(json.dumps({"task_id": TASK, "run_nonce": NONCE, "status": "cancelled",
                                "schema_version": 2, "placement": {"server": SERVER}}))
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda _: Mock(settings=transfer.settings,
                                                                          hands=lambda _: transfer.hands))
    with transfer.run._locked() as state:
        state["nonce"] = "b" * 32
    with pytest.raises(ValueError, match="placement identity mismatch"):
        worker.fetch_placed_artifacts(TASK, NONCE)
    assert len(transfer.calls) == calls
    with transfer.run._locked() as state:
        state["nonce"] = NONCE
    result = worker.fetch_placed_artifacts(TASK, NONCE)
    assert result["state"] == "promoted" and json.loads(path.read_text())["placement"]["artifacts"] == result
    assert sum(p.stat().st_size for p in transfer.target.iterdir()) == count * size


def test_waiting_collectors_and_ten_retries_leave_refusals_final(tmp_path, monkeypatch):
    """Two blocked collectors with an already journalled copy must both reread the first collector's receipt."""
    import os
    import subprocess
    import sys

    transfer = Transfer(tmp_path, monkeypatch)
    (transfer.source / "good").write_bytes(b"safe")
    (transfer.source / "link").symlink_to("good")
    os.mkfifo(transfer.source / "fifo")
    run = transfer.run
    index = pl.ChargeIndex(run.path.parent)
    journal = index._path(SERVER, TASK, NONCE).with_suffix(".kept")
    journal.parent.mkdir(parents=True, exist_ok=True)
    row = dict(task=TASK, nonce=NONCE, h=H, launch=1, artifacts="kept", due=0, delay=1, budget=10, bytes=4)
    journal.write_text(json.dumps(row))
    staged = run.path.with_name(run.path.name.removesuffix(".placement.json") + ".collect")
    child = """
import sys, fcntl
from pathlib import Path
from unittest.mock import Mock
from lu_machinery.dispatcher import placement as pl
real = fcntl.flock
def signal(fd, op):
    if op == fcntl.LOCK_EX:
        try:
            real(fd, op | fcntl.LOCK_NB)
        except BlockingIOError:
            print("waiting", flush=True)
    real(fd, op)
fcntl.flock = signal
hands = Mock()
hands.get.side_effect = AssertionError("copied twice")
run = pl.PlacementRun(Path(sys.argv[1]), hands, pl.PlacementSettings())
assert run.collect_artifacts()["state"] == "kept" and not hands.mock_calls
"""
    with pl.task_state_lock(staged):
        waiters = [subprocess.Popen([sys.executable, "-c", child, str(run.path)], stdout=subprocess.PIPE)
                   for _ in range(2)]
        for process in waiters:
            assert process.stdout.readline() == b"waiting\n"
        outcome = run.collect_artifacts()
        assert outcome["state"] == "kept" and set(outcome["omitted"]) == {"symlink", "special_file"}
        assert (transfer.target / "good").read_bytes() == b"safe"
    assert [p.wait(timeout=10) for p in waiters] == [0, 0]
    calls = len(transfer.calls)
    for _ in range(10):
        journal.write_text(json.dumps(row))
        pl._retry_kept(index, transfer.hands, lambda _: run.collect_artifacts()["state"] != "kept")
    assert len(transfer.calls) == calls and journal.exists()


def test_start_settlement_and_relay_pass_a_live_stream(tmp_path, monkeypatch):
    """Stalling a peer write cannot hold up admission, another settlement or a live writer's relay."""
    import io
    import threading

    from lu_machinery.fleet_comms import authority, peer_relay
    from lu_machinery.telemetry import emit

    transfer = Transfer(tmp_path, monkeypatch)
    (transfer.source / "good").write_bytes(b"safe")
    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _: False)
    monkeypatch.setenv("LU_TASKS_DIR", str(transfer.tasks))
    monkeypatch.delenv(peer_relay.RELAY_ENV, raising=False)
    monkeypatch.setattr(authority, "unread_stop", lambda _: None)
    events = []
    monkeypatch.setattr(emit, "emit_event", lambda kind, fields: events.append((kind, fields)))
    other = "next"
    writer = {"schema_version": 2, "task_id": "writer", "run_nonce": NONCE, "mode": "workspace-write",
              "status": "running", "placement": {"server": SERVER}}
    (transfer.tasks / "writer.json").write_text(json.dumps(writer))
    index = pl.ChargeIndex(transfer.run.path.parent)
    for task in (TASK, other):
        index.open(pl.Charge(SERVER, task, NONCE, pl.run_hash(task, NONCE), 1, "start"))
    pl.PlacementRun.create(transfer.run.path.parent, task_record={}, task_id=other, nonce=NONCE, server=SERVER,
                           mode="read-only", hard_deadline=None, hands=transfer.hands, settings=transfer.settings)
    started, resume = threading.Event(), threading.Event()

    def hold():
        started.set()
        assert resume.wait(10)

    transfer.during = hold
    with ThreadPoolExecutor(max_workers=2) as pool:
        copy = pool.submit(transfer.run.collect_artifacts)
        try:
            assert started.wait(5)
            args = (transfer.tasks, transfer.hands, transfer.settings)
            pool.submit(worker.reconcile_placement, *args, settled_run=(other, NONCE)).result(timeout=5)
            assert index.lookup(SERVER, other, NONCE) is None
            pool.submit(worker.reconcile_placement, *args).result(timeout=5)
            assert index.lookup(SERVER, TASK, NONCE)
            raw = json.dumps({"verb": "scope", "task": "writer"})
            assert pool.submit(peer_relay.serve, SERVER, raw, io.BytesIO()).result(timeout=5) == 0
            assert not copy.done()
        finally:
            resume.set()
        assert copy.result()["state"] == "promoted"
    assert any(k == "placement_start" and d["collect_wait_s"] < 5 for k, d in events)
    assert any(k == "placement_copy" and d["connections"] <= 3 and d["bytes"] == 4 for k, d in events)


def test_binary_frames_cross_real_ssh_reader(tmp_path, monkeypatch):
    """One read can contain part of the header, part of a length or several bodies including empty files."""
    import sys

    from lu_machinery.dispatcher import hands_ssh

    run = hands_ssh._run
    transfer = Transfer(tmp_path, monkeypatch)
    monkeypatch.setattr(hands_ssh, "_run", run)
    # Execute the forced command locally, with only systemd's quiet verdict stubbed.
    program = """
import sys
from pathlib import Path
from lu_machinery.dispatcher import hands_serve as hs
host = hs.Host(hs.ServeSettings("peer", Path(sys.argv[1]), "a"*64), Path("settings"))
host._launch_busy = lambda *_: False
sys.exit(hs.serve(host, sys.argv[2], sys.stdin.buffer, sys.stdout.buffer))
"""
    verbs = []

    def argv(raw, **kwargs):
        verbs.append(json.loads(raw)["verb"])
        return [sys.executable, "-c", program, str(transfer.peer.root), raw]

    monkeypatch.setattr(transfer.hands, "argv", argv)
    files = {"first": bytes(range(256)) * 2048, "second": b"", "third": b'{"ok":true}\n'}
    for name, data in files.items():
        (transfer.source / name).write_bytes(data)
    assert transfer.run.collect_artifacts()["state"] == "promoted"
    assert verbs.count("artifacts") == 1
    assert {p.name: p.read_bytes() for p in transfer.target.iterdir()} == files


@pytest.mark.parametrize("vanished", [False, True])
def test_interrupted_copy_rejects_a_changed_or_missing_manifest(tmp_path, monkeypatch, vanished):
    """No manifest after a disconnect cannot mean the peer never had files."""
    transfer = Transfer(tmp_path, monkeypatch)
    (transfer.source / "good").write_bytes(b"safe")
    transfer.cut = 9
    with pytest.raises(pl.HandsReplyLost):
        transfer.run.collect_artifacts()
    manifest = transfer.launch / "artifacts" / pl.ARTIFACT_MANIFEST
    if vanished:
        manifest.unlink()
    else:
        manifest.write_bytes(manifest.read_bytes().replace(b"good", b"else"))
    assert transfer.run.collect_artifacts()["state"] == "kept" and not transfer.target.exists()


def test_refusal_after_first_frame_exits_without_appending_json(tmp_path, monkeypatch):
    """A missing later file used to mix an error header into an already successful binary reply."""
    import io

    from lu_machinery.dispatcher import hands_serve

    transfer = Transfer(tmp_path, monkeypatch)
    for name in ("a", "b"):
        (transfer.source / name).write_bytes(b"first")
    exported = transfer.peer._exported_artifacts(H, transfer.launch)
    (exported / "artifact-1").unlink()
    out = io.BytesIO()
    monkeypatch.setattr(hands_serve, "sys", Mock(stdout=Mock(buffer=out), stderr=io.StringIO()))
    monkeypatch.setattr(hands_serve.ServeSettings, "load", lambda _: transfer.peer.settings)
    monkeypatch.setattr(hands_serve, "Host", lambda *_: transfer.peer)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", json.dumps({
        "v": hands_serve.PROTOCOL, "verb": "artifacts", "h": H, "n": 1, "selected": "11",
    }))
    assert hands_serve.main(["--settings", "/settings"]) != 0
    assert out.getvalue() == b'{"ok":true}\n' + (5).to_bytes(8) + b"first"


def test_recovery_retry_replaces_kept_disposition_on_the_terminal_task(tmp_path, monkeypatch):
    """A successful recovery retry used to leave the task's worktree disposition stuck at kept."""
    transfer = Transfer(tmp_path, monkeypatch)
    monkeypatch.setenv("LU_TASKS_DIR", str(transfer.tasks))
    path = transfer.tasks / f"{TASK}.json"
    path.write_text(json.dumps({"task_id": TASK, "run_nonce": NONCE, "status": "failed", "schema_version": 2,
                                "placement": {"server": SERVER}, "worktree_disposition_reason": "unknown"}))
    with transfer.run._locked() as state:
        state.update(mode="workspace-write", status="failed", recovery_tree={"dirty": True},
                     recovery_bundle={"state": "kept", "error": "placement_recovery_failed"})
    worker._mirror_copy(transfer.run)
    assert json.loads(path.read_text())["worktree_disposition_reason"] == "placed_dirty_kept"
    with transfer.run._locked() as state:
        state["recovery_bundle"] = {"state": "promoted", "path": f"{TASK}.artifacts/placed-{NONCE}.bundle"}
    worker._mirror_copy(transfer.run)
    task = json.loads(path.read_text())
    assert task["worktree_disposition_reason"] == "placed_dirty_recovered"
    assert task["placement"]["recovery_bundle"]["state"] == "promoted"


@pytest.fixture
def refused(tmp_path, monkeypatch):
    """Retain a launch under an older file limit, then run settlement with today's exporter."""
    from lu_machinery.fleet_comms import authority

    transfer = Transfer(tmp_path, monkeypatch)
    with transfer.run._locked() as record:
        record.update(status="done")
    env = transfer.source / "env"
    env.mkdir()
    (env / "pyvenv.cfg").write_bytes(b"test")
    index = pl.ChargeIndex(transfer.run.path.parent)
    charge = index.open(pl.Charge(SERVER, TASK, NONCE, H, 1, "start"))
    transfer.journal = charge.with_suffix(".kept")
    transfer.trash = transfer.peer.root / "trash" / H
    transfer.now = 1000000
    monkeypatch.setattr(pl, "time", Mock(time=lambda: transfer.now))
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda: pl.PlacementConfiguration(transfer.settings))
    monkeypatch.setattr(authority, "open_authority_service", lambda: authority.AuthorityService(root=tmp_path / "plane"))

    def settle():
        worker.reconcile_placement(transfer.tasks, transfer.hands, transfer.settings, settled_run=(TASK, NONCE))

    transfer.settle = settle
    with monkeypatch.context() as old:
        old.setattr(pl, "export_artifacts", Mock(side_effect=pl.PlacementError("placement_artifacts_invalid_file_count")))
        settle()
    assert transfer.trash.exists() and not charge.exists()
    row = json.loads(transfer.journal.read_text())
    assert row["reason"].endswith("_file_count")
    transfer.now = row["due"]
    transfer.source = transfer.trash / transfer.source.relative_to(transfer.peer.run_dir(H))
    return transfer


def test_repaired_export_has_only_test_folders(refused):
    """A positive test-only manifest used to leave a successful retry stuck awaiting promotion."""
    refused.settle()
    assert refused.run.read()["artifacts"] == {"state": "none", "test_artifacts": {"folders": 1, "bytes": 4}}
    assert not refused.trash.exists() and not refused.journal.exists()


def test_retry_records_changed_refusal_then_resumes_after_crash(refused, monkeypatch):
    """A new reason must survive backoff and an interrupted stream must resume from verified files."""
    for name in ("a", "b"):
        (refused.source / name).write_bytes(name.encode())
    with monkeypatch.context() as broken:
        broken.setattr(pl, "export_artifacts", Mock(side_effect=pl.PlacementError("placement_artifacts_invalid_read_error")))
        refused.settle()
    row = json.loads(refused.journal.read_text())
    assert row["reason"] == refused.run.read()["artifacts"]["error"] and row["reason"].endswith("_read_error")
    assert row["due"] - refused.now == 2 * refused.settings.retry_interval_s
    refused.settle()
    assert not refused.target.exists()
    refused.now = row["due"]
    class Crash(BaseException):
        pass

    def interrupt():
        if refused.cut == 1:  # exactly one complete frame staged
            raise Crash

    refused.cut = 10
    refused.during = interrupt
    with pytest.raises(Crash):
        refused.settle()
    refused.cut = None
    assert refused.trash.exists() and not refused.target.exists()
    refused.now = json.loads(refused.journal.read_text())["due"]
    refused.settle()
    assert [r["selected"] for r in refused.calls if "selected" in r] == ["11", "01"]
    assert {p.name: p.read_bytes() for p in refused.target.iterdir()} == {"a": b"a", "b": b"b"}
    assert not refused.trash.exists() and not refused.journal.exists()


@pytest.mark.parametrize("damage", ["record", "source"])
def test_retry_stops_with_reason_without_deleting_damaged_run(refused, damage):
    """A missing record or missing retained source cannot prove an empty result."""
    if damage == "record":
        refused.run.path.unlink()
    else:
        refused.source.rename(refused.source.with_suffix(".lost"))
    refused.settle()
    row = json.loads(refused.journal.read_text())
    assert row["stopped"] and ("record" in row["reason"] if damage == "record" else "not_listed" in row["reason"])
    refused.now += 86400
    refused.calls.clear()
    refused.settle()
    assert refused.trash.exists() and not [r for r in refused.calls if r["verb"] != "list"]
    assert json.loads(refused.journal.read_text()) == row


def test_new_wheel_retries_old_limit_once_during_backoff(refused, monkeypatch):
    """A fixed release should get a chance immediately even if the old one reached its retry ceiling."""
    (refused.source / "notes").write_bytes(b"ready")
    row = json.loads(refused.journal.read_text())
    row.update(delay=row["budget"], due=refused.now + row["budget"], release="a" * 64)
    refused.journal.write_text(json.dumps(row))
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda: pl.PlacementConfiguration(refused.settings,
                                                                                            wheel_sha256="b" * 64))
    refused.settle()
    assert (refused.target / "notes").read_bytes() == b"ready"
    assert not refused.trash.exists() and not refused.journal.exists()


@pytest.mark.parametrize("stage", ["census", "recovery", "delete"])
def test_start_passes_slow_retained_tree_walk(refused, monkeypatch, stage):
    """A retry can spend longer walking a retained tree than the peer's entire start lock budget."""
    import threading

    from lu_machinery.dispatcher import hands_serve

    (refused.source / "notes").write_bytes(b"ready")
    entered, finish = threading.Event(), threading.Event()

    def hold():
        entered.set()
        assert finish.wait(10)

    if stage == "census":
        row = json.loads(refused.journal.read_text())
        row.pop("bytes", None)
        refused.journal.write_text(json.dumps(row))
        measure = pl.scratch._StorageCensus.measure

        def slow_measure(self, path, *args, **kwargs):
            if path == refused.trash:
                hold()
            return measure(self, path, *args, **kwargs)

        monkeypatch.setattr(pl.scratch._StorageCensus, "measure", slow_measure)
    elif stage == "recovery":
        export = refused.peer._exported_recovery

        def slow_export(*args):
            hold()
            return export(*args)

        monkeypatch.setattr(refused.peer, "_exported_recovery", slow_export)
    else:
        remove = hands_serve._remove_durable

        def slow_remove(path):
            if path == refused.trash:
                hold()
            remove(path)

        monkeypatch.setattr(hands_serve, "_remove_durable", slow_remove)
    with ThreadPoolExecutor(max_workers=2) as pool:
        retry = pool.submit(refused.settle)
        try:
            assert entered.wait(5)
            start = pool.submit(worker.reconcile_placement, refused.tasks, refused.hands, refused.settings)
            start.result(timeout=2)
            assert not retry.done()
        finally:
            finish.set()
        retry.result(timeout=5)
    assert (refused.target / "notes").read_bytes() == b"ready"
    assert not refused.trash.exists()


def test_restore_missing_journal_requires_exact_retained_launch(refused, monkeypatch):
    """Only matching terminal and peer records can restart a lost retry, without an active charge."""
    monkeypatch.setenv("LU_TASKS_DIR", str(refused.tasks))
    path = refused.tasks / f"{TASK}.json"
    path.write_text(json.dumps({"task_id": TASK, "run_nonce": NONCE, "status": "done",
                                "schema_version": 2, "placement": {"server": SERVER}}))
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda location=None: Mock(
        settings=refused.settings, hands=lambda _: refused.hands, wheel_sha256="a" * 64))
    refused.journal.unlink()
    (refused.source / "notes").write_bytes(b"ready")
    later = refused.trash / "launches" / "2"
    later.mkdir()
    with pytest.raises(pl.HandsRefused):
        worker.restore_placed_retry(TASK, NONCE)
    assert not refused.journal.exists()
    later.rmdir()
    worker.restore_placed_retry(TASK, NONCE)
    with pytest.raises(FileExistsError):
        worker.restore_placed_retry(TASK, NONCE)
    assert refused.journal.exists() and refused.trash.exists()
    refused.settle()
    assert (refused.target / "notes").read_bytes() == b"ready"
    assert not refused.journal.exists() and not refused.trash.exists()


def test_repeat_limit_waits_for_release_after_backoff_ceiling(refused, monkeypatch):
    """Do not repeatedly walk the same oversized export every ten minutes forever."""
    (refused.source / "notes").write_bytes(b"ready")
    row = json.loads(refused.journal.read_text())
    row.update(delay=row["budget"], release="a" * 64)
    refused.journal.write_text(json.dumps(row))
    wheel = "a" * 64
    monkeypatch.setattr(pl.PlacementConfiguration, "load", lambda: pl.PlacementConfiguration(refused.settings,
                                                                                            wheel_sha256=wheel))
    with monkeypatch.context() as old:
        old.setattr(pl, "export_artifacts", Mock(side_effect=pl.PlacementError("placement_artifacts_invalid_file_count")))
        refused.settle()
    refused.now += row["budget"] * 2
    refused.settle()
    assert refused.trash.exists() and not refused.target.exists()
    wheel = "b" * 64
    refused.settle()
    assert not refused.trash.exists() and (refused.target / "notes").read_bytes() == b"ready"


def run_git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True, timeout=60).stdout.strip()


def tree_of(root: Path) -> dict[str, tuple[bytes, bool]]:
    return {str(p.relative_to(root)): (p.read_bytes(), bool(p.stat().st_mode & stat.S_IXUSR))
            for p in root.rglob("*") if p.is_file()}


class Copied(Transfer):
    """A result with an unpacked repository above both the file and the directory limit, and files of its own."""

    def __init__(self, tmp_path, monkeypatch, folders):
        super().__init__(tmp_path, monkeypatch)
        origin = tmp_path / "origin"
        origin.mkdir()
        run_git(origin, "init", "-qb", "main")
        for i in range(folders):
            folder = origin / f"dir {i}"
            folder.mkdir()
            (folder / "a").write_text(f"a{i}")
            (folder / "b").write_text(f"b{i}")
        (origin / "tool").write_text("#!/bin/sh\r\n")
        (origin / "tool").chmod(0o755)
        (origin / "назва").write_text("old")
        run_git(origin, "add", ".")
        run_git(origin, "commit", "-qm", "one")
        run_git(origin, "switch", "-qc", "topic")
        (origin / "merged").write_text("came by a merge")
        run_git(origin, "add", ".")
        run_git(origin, "commit", "-qm", "topic")
        run_git(origin, "switch", "-q", "main")
        (origin / "назва").write_text("new")
        run_git(origin, "commit", "-qam", "two")
        run_git(origin, "merge", "-q", "--no-ff", "-m", "merge", "topic")
        run_git(origin, "switch", "-qc", "side")
        (origin / "side").write_text("only on a branch")
        run_git(origin, "add", ".")
        run_git(origin, "commit", "-qm", "side")
        self.side = run_git(origin, "rev-parse", "side")
        for clone in (self.peer.root / "primary", tmp_path / "main-clone"):
            run_git(tmp_path, "clone", "-q", str(origin), str(clone))
        self.main = tmp_path / "main-clone"
        monkeypatch.setattr(git, "resolve_repo", lambda key: (self.main, {}) if key == "org/repo" else pytest.fail(key))
        copy = self.source / "repo"
        copy.mkdir()
        archive = subprocess.run(["git", "archive", "side"], cwd=origin, check=True, capture_output=True,
                                 timeout=60).stdout
        subprocess.run(["tar", "x", "-C", str(copy)], input=archive, check=True, timeout=60)
        (copy / "dir 7" / "a").write_text("a7!")
        (self.source / "old").write_text("old")  # published once, no longer on the tip
        (self.source / "note.md").write_text("finding")
        self.travels = {"note.md", "repo/side", "repo/dir 7/a"}

    def forge(self, change, folder="") -> None:
        """Let the peer send another list under a manifest that matches it."""
        exported = self.peer._exported_artifacts(H, self.launch)
        manifest = exported / pl.ARTIFACT_MANIFEST
        doc = json.loads(manifest.read_text())
        index = next(i for i, row in enumerate(doc["files"]) if row["path"] == doc["published"])
        rows = json.loads((exported / f"artifact-{index}").read_text())
        change({row["path"]: row for row in rows})
        data = json.dumps(rows).encode()
        (exported / f"artifact-{index}").write_bytes(data)
        doc["published"] = folder + doc["published"]
        doc["files"][index].update(path=doc["published"], size=len(data), sha256=pl._sha256(data))
        manifest.write_text(json.dumps(doc))


@pytest.fixture
def copied(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "MAX_ARTIFACT_FILES", 10)
    monkeypatch.setattr(pl, "_MAX_ARTIFACT_DIRS", 10)
    return Copied(tmp_path, monkeypatch, 12)


def test_only_unique_files_travel_and_the_list_restores_the_tree(tmp_path, monkeypatch):
    """More files and folders than the limits allow used to refuse the whole result. One changed byte, or a blob
    known only from a side branch, must travel."""
    copied = Copied(tmp_path, monkeypatch, 1100)
    assert len(tree_of(copied.source)) > pl.MAX_ARTIFACT_FILES and pl._MAX_ARTIFACT_DIRS < 1100
    result = copied.run.collect_artifacts()
    assert result["state"] == "promoted", result
    installed = tree_of(copied.target)
    assert installed.keys() == {*copied.travels, result["published"]} and result["count"] == 4
    source = tree_of(copied.source)
    assert all(installed[path][0] == source[path][0] for path in copied.travels)
    rows = json.loads(installed[result["published"]][0])
    assert {row["path"] for row in rows} == source.keys() - copied.travels
    for row in rows[:3] + [row for row in rows if row["path"] in ("old", "repo/merged")]:
        assert row["repository"] == "org/repo"
        assert row["blob"] in run_git(copied.main, "ls-tree", "-r", row["commit"])
    dest = tmp_path / "restored"
    assert pl.restore_published(copied.target / result["published"], dest) == len(rows)
    assert tree_of(dest) == source


def test_a_result_inside_the_limits_travels_whole(copied):
    """A published file that the worker handed over on purpose must stay readable without Git."""
    for folder in (copied.source / "repo").glob("dir *"):
        shutil.rmtree(folder)
    result = copied.run.collect_artifacts()
    assert result["state"] == "promoted" and "published" not in result
    assert tree_of(copied.target).keys() == tree_of(copied.source).keys()


@pytest.mark.parametrize("origin", ["https://example.invalid/org/repo.git", "git@example.invalid:org/repo.git",
                                    "ssh://git@example.invalid/org/repo"])
def test_each_spelling_of_an_origin_names_the_repository(copied, origin):
    """An SSH origin used to give main a name that it could never resolve, in a list the peer then kept."""
    clones = copied.peer.settings.repositories
    object.__setattr__(copied.peer.settings, "repositories", {origin: next(iter(clones.values()))})
    assert copied.run.collect_artifacts()["state"] == "promoted"


@pytest.mark.parametrize("room", [0, -1])
def test_only_what_travels_counts_toward_the_byte_limit(copied, monkeypatch, room):
    """A published file read after most of the room was used refused the result. A list that no longer fits must be
    refused on the peer, with the limit that ends the retries until a release."""
    (copied.source / "large").write_text("only copy" * 2000)
    published = "".join(f"{n}\n" for n in range(3000))
    origin = copied.main.parent / "origin"
    run_git(origin, "switch", "-q", "main")
    (origin / "big").write_text(published)
    run_git(origin, "add", ".")
    run_git(origin, "commit", "-qm", "big")
    for clone in (copied.main, copied.peer.root / "primary"):
        run_git(clone, "fetch", "-q", "origin")
    (copied.source / "repo" / "big").write_text(published)
    source, repositories = copied.source, copied.peer.settings.repositories
    out = copied.tasks / "out"
    out.mkdir()
    pl.export_artifacts(source, out, collect=True, repositories=repositories)
    sent = sum(f.stat().st_size for f in out.iterdir() if f.name != pl.ARTIFACT_MANIFEST)
    assert sent - 18000 < len(published) < sent
    monkeypatch.setattr(pl.PlacementSettings, "import_budget_bytes", sent + room)
    scandir = pl.os.scandir

    @pl.contextmanager
    def unique_first(fd):
        with scandir(fd) as entries:
            yield sorted(entries, key=lambda entry: (entry.is_dir(), entry.name))

    monkeypatch.setattr(pl.os, "scandir", unique_first)
    result = copied.run.collect_artifacts()
    if room:
        assert result["error"] == "placement_import_refused:get_placement_artifacts_invalid_byte_budget"
    else:
        assert result["state"] == "promoted"


@pytest.mark.parametrize("lie", ["side branch", "wrong commit", "wrong size", "twice", "escape", "unknown repository",
                                 "list in a folder"])
def test_a_false_list_is_refused(copied, monkeypatch, lie):
    """Main must not give up the only copy of a file on the peer's word."""
    if lie == "unknown repository":
        monkeypatch.setattr(git, "resolve_repo", lambda key: (_ for _ in ()).throw(ValueError(key)))

    def change(rows):
        row = rows["repo/tool"]
        if lie == "side branch":
            row.update(blob=run_git(copied.main, "rev-parse", f"{copied.side}:side"), commit=copied.side, size=16)
        elif lie == "wrong commit":
            row["commit"] = copied.side
        elif lie == "wrong size":
            row["size"] += 1
        elif lie == "twice":
            row["path"] = "note.md"
        elif lie == "escape":
            row["path"] = "../tool"

    copied.forge(change, folder="sub/" if lie == "list in a folder" else "")
    before = tree_of(copied.source)
    assert worker._collect_placed_artifacts(copied.run) is False
    result = copied.run.read()["artifacts"]
    assert result["state"] == "kept" and result["error"].startswith("placement_import_refused:published_")
    assert not copied.target.exists() and tree_of(copied.source) == before


@pytest.mark.parametrize("point", ["stream", "check", "installed"])
def test_a_crash_loses_nothing(copied, monkeypatch, tmp_path, point):
    """Whatever main has when it dies, the peer keeps its files and the next attempt completes the same result."""
    class Died(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Died

    before = tree_of(copied.source)
    with monkeypatch.context() as patch:
        if point == "stream":
            copied.cut = 30
        elif point == "check":
            patch.setattr(pl, "_published_rows", die)
        else:
            rename = pl.os.rename

            def renamed(source, *args, **kwargs):
                rename(source, *args, **kwargs)
                if Path(source).name == "tree":
                    die()

            patch.setattr(pl.os, "rename", renamed)
        with pytest.raises((Died, pl.HandsReplyLost)):
            copied.run.collect_artifacts()
    assert "artifacts" not in copied.run.read() and tree_of(copied.source) == before
    assert copied.target.exists() is (point == "installed")
    result = copied.run.collect_artifacts()
    assert result["state"] == "promoted"
    pl.restore_published(copied.target / result["published"], tmp_path / "restored")
    assert tree_of(tmp_path / "restored") == before


@pytest.mark.parametrize("files, recovery, answer", [
    ("links", "import_disk_floor", ("import_disk_floor", False)),
    ("published_unproven", "get_placement_recovery_too_large", ("published_unproven", False)),
    ("import_disk_floor", "digest_mismatch", ("import_disk_floor", False)),
    ("get_placement_artifacts_invalid_file_count", "import_disk_floor", ("import_disk_floor", False)),
    ("get_placement_artifacts_invalid_file_count", "get_released", ("get_placement_artifacts_invalid_file_count", False)),
    ("links", "get_released", ("links", True)),
])
def test_retries_end_only_when_both_parts_have_ended(copied, files, recovery, answer):
    """A lasting failure of the files or of the recovery used to stop the attempts for the part that still could arrive."""
    prefix = "placement_import_refused:"
    index = pl.ChargeIndex(copied.run.path.parent)
    with copied.run._locked() as record:
        record["artifacts"] = {"state": "kept", "error": prefix + files,
                               **({"omitted": {"symlink": ["0" * 64]}} if files == "links" else {})}
        record["recovery_bundle"] = {"state": "kept", "error": prefix + recovery}
    reason, stopped = pl._retry_copy(index, copied.hands, pl.Charge(SERVER, TASK, NONCE, H, 0, ""),
                                     {"launch": 1, "artifacts": "kept"}, lambda _: False)
    assert (reason.removeprefix(prefix), stopped) == answer


# A worker's own tool: it asks the package for the task store, as our commands do, and writes its hand-off there.
_TOOL = """
import os
from lu_machinery.common.task_store_paths import tasks_dir
folder = tasks_dir() / (os.environ["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] + ".artifacts")
folder.mkdir(exist_ok=True)
(folder / "handoff.md").write_text("only copy")
"""


class PlacedWriter(Transfer):
    """A placed write launch on a server with a host binding. The provider is a real process of the bound interpreter."""

    def __init__(self, tmp_path, monkeypatch):
        from lu_machinery import host_context
        from tests.conftest import HOST_BINDING_ENV_VARS
        from tests.host_context.conftest import build_host_layout

        self.host = build_host_layout(tmp_path / "host")
        state = Path(self.host.data["state_root"])
        super().__init__(tmp_path, monkeypatch, peer=state / "hands")
        shutil.rmtree(self.launch / "out" / ".task")
        self.shared = state / "batch_state" / "tasks" / f"{TASK}.artifacts"
        for name in HOST_BINDING_ENV_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(host_context.CONTEXT_ENV, str(self.host.file))
        monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(tmp_path))
        monkeypatch.setenv(worker.ownership.TASK_ID_ENV, TASK)
        self.patch = monkeypatch

    def write(self, n=1, code=_TOOL):
        """Run launch ``n`` to its end and return the server's own record of it."""
        from types import SimpleNamespace

        from lu_machinery.dispatcher import checks

        out = self.peer.launch_dir(H, n) / "out"
        out.mkdir(parents=True, exist_ok=True)
        checkout = self.peer.run_dir(H) / "checkout"
        checkout.mkdir(exist_ok=True)
        request = dict(task_id=TASK, run_nonce=NONCE, agent="codex", model="m", effort="high", mode="workspace-write",
                       provider=None, claude_account=None, codex_account=None, agy_account=None, agy_inputs=[],
                       recipient="claude-cto", hard_timeout=60.0, silence_timeout=0.0, initial_response_timeout=60.0,
                       options={"placement_github_networks": ""})
        with self.patch.context() as unit:
            for name, value in {"_placed_write_start": "a" * 40, "_push_gate_refusal": None, "_finish_placed_write": None}.items():
                unit.setattr(worker, name, lambda *_a, _value=value, **_kw: _value)
            unit.setattr(worker, "_admit_invocation", lambda _spec, invocation, _record: invocation)
            unit.setattr(worker, "_placed_write_invocation", lambda invocation, _tree: invocation)
            unit.setattr(worker, "_build_invocation", lambda spec, **_kw: worker.Invocation(
                [str(self.host.python), "-I", "-B", "-c", code], b"",
                {**self.host.env, worker.ownership.TASK_ID_ENV: TASK, "PATH": "/usr/bin:/bin"}, None))
            unit.setattr(worker.providers, "load", lambda _agent: SimpleNamespace(terminal_result_observer=None))
            unit.setattr(worker.scratch, "start", lambda *_: None)
            unit.setattr(checks, "check_model_admission", lambda *_: None)
            unit.setattr(pl, "validate_request", lambda *_a, **_kw: request)
            status = worker.run_placed_provider(task_id=TASK, run_nonce=NONCE, launch_number=n, worktree=checkout,
                                                run_dir=out, peer_state=self.peer.root, blobs={"prompt": b"", "spec": b""})
        assert status == 0, (out / "stderr").read_text()
        with self.run._locked() as record:
            record["current_launch"] = n
        path = out / ".task" / "task.json"
        return json.loads(path.read_text()) if path.exists() else {}


@pytest.fixture
def placed(tmp_path, monkeypatch):
    return PlacedWriter(tmp_path, monkeypatch)


def test_a_file_written_to_the_servers_task_store_comes_home(placed):
    """Defect class: tasks_dir() names the server's own store inside a placed launch, so a hand-off stayed there unseen."""
    record = placed.write()
    result = placed.run.collect_artifacts()
    assert result["state"] == "promoted" and tree_of(placed.target) == {"handoff.md": (b"only copy", False)}
    assert not placed.shared.is_symlink() and not placed.shared.exists() and "artifacts_not_linked" not in record


def test_a_placed_writer_without_files_still_counts_as_none(placed):
    """Defect class: the empty folder behind the link reaches main as a copy of nothing."""
    placed.write(code="")
    assert placed.run.collect_artifacts()["state"] == "none" and not placed.target.exists()


@pytest.mark.parametrize("kind", ["folder", "foreign link"])
def test_files_in_a_folder_that_main_does_not_collect_are_reported(placed, tmp_path, monkeypatch, kind):
    """Defect class: an older folder of the same name takes the files, is replaced, or nobody hears of them."""
    real = placed.shared if kind == "folder" else tmp_path / "elsewhere"
    real.mkdir(parents=True)
    (real / "old").write_text("not ours")
    if kind != "folder":
        placed.shared.parent.mkdir(parents=True)
        placed.shared.symlink_to(real)
    record = placed.write()
    assert record["artifacts_not_linked"] == "FileExistsError"
    assert tree_of(real) == {"old": (b"not ours", False), "handoff.md": (b"only copy", False)}
    assert placed.shared.is_symlink() is (kind != "folder")
    alert = Mock()
    monkeypatch.setattr(worker.change_audit, "_alert", alert)
    assert worker._collect_placed_artifacts(placed.run) is True
    assert json.loads((placed.target / worker.NOT_COLLECTED).read_text()) == {"count": 1, "files": ["handoff.md"]}
    (_, text), = (call.args for call in alert.call_args_list)
    assert worker.NOT_COLLECTED in text and TASK in text


def test_a_folder_put_in_place_of_the_link_is_reported(placed):
    """Defect class: a worker that clears its folder first turns the link into a folder that nobody collects."""
    placed.write(code=_TOOL.replace("folder.mkdir(exist_ok=True)", "folder.unlink(); folder.mkdir()"))
    placed.run.collect_artifacts()
    assert json.loads((placed.target / worker.NOT_COLLECTED).read_text())["files"] == ["handoff.md"]


_DAMAGE = {
    "folder removed": "own.rmdir()",
    "folder is a link": "own.rmdir(); own.symlink_to(outside)",
    "parent is a link": "own.parent.rename(own.parent.with_name('moved')); own.parent.symlink_to(outside)",
    "folder is read-only": "own.chmod(0o500)",
    "name is taken": "(own / 'not-collected.json').mkdir()",
}


@pytest.mark.parametrize("damage", _DAMAGE)
def test_left_files_are_reported_whatever_the_worker_did_to_its_own_folder(placed, tmp_path, monkeypatch, damage):
    """Defect class: a damaged launch folder loses the list, or a link in its path leads the list out of the launch."""
    placed.shared.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    code = f"from pathlib import Path\nown, outside = Path({str(placed.source)!r}), Path({str(outside)!r})\n{_DAMAGE[damage]}\n"
    placed.write(code=_TOOL + code)
    alert = Mock()
    monkeypatch.setattr(worker.change_audit, "_alert", alert)
    worker._collect_placed_artifacts(placed.run)
    assert alert.call_count == 1 and not [*outside.rglob("*.artifacts"), *outside.rglob("not-collected*")]
    if "link" not in damage:  # main refuses a folder behind a link, and that is its alert
        assert json.loads((placed.target / worker.NOT_COLLECTED).read_text())["files"] == ["handoff.md"]


_NOT_A_LAUNCH = ["runs/../../elsewhere/out/.task", f"runs/{H}/launches/../../../../elsewhere/out/.task", "runs/fake/out/.task"]


@pytest.mark.parametrize("target", _NOT_A_LAUNCH)
def test_a_link_that_only_resembles_a_launch_link_is_foreign(placed, target):
    """Defect class: a link that leaves the runs folder, or names no launch, is removed as if a crashed launch left it."""
    link = f"{placed.peer.root}/{target}/{TASK}.artifacts"
    placed.shared.parent.mkdir(parents=True)
    placed.shared.symlink_to(link)
    assert placed.write(code="")["artifacts_not_linked"] == "FileExistsError"
    assert os.readlink(placed.shared) == link


@pytest.mark.parametrize("target", ["runs/fake/out/.task", f"runs/{H}/launches/7/out/.task"])
def test_files_behind_a_link_that_the_worker_changed_are_reported(placed, target):
    """Defect class: a link that looks like another launch's hides the files that this worker wrote through it."""
    other = placed.peer.root / target / f"{TASK}.artifacts"
    swap = f"import os\nos.makedirs({str(other)!r}); os.unlink({str(placed.shared)!r}); os.symlink({str(other)!r}, {str(placed.shared)!r})\n"
    placed.write(code=swap + _TOOL)
    placed.run.collect_artifacts()
    assert json.loads((placed.target / worker.NOT_COLLECTED).read_text())["files"] == ["handoff.md"]
    assert (other / "handoff.md").read_text() == "only copy"


@pytest.mark.parametrize("first", ["ended", "crashed"])
def test_the_next_launch_of_a_run_takes_over_the_folder(placed, first):
    """Defect class: a link left between its creation and the provider's start sends the next launch's files to the old one."""
    folder = placed.source
    if first == "ended":
        placed.write(code="")
    else:
        folder.parent.mkdir()
        dead = worker._collected_artifacts({"task_id": TASK}, folder, placed.peer.root)
        dead.__enter__()  # never left: the process died before it started the provider
        assert placed.shared.readlink() == folder
    record = placed.write(2)
    assert "artifacts_not_linked" not in record and not placed.shared.is_symlink() and tree_of(folder) == {}
    assert placed.run.collect_artifacts()["state"] == "promoted"
    assert tree_of(placed.target) == {"handoff.md": (b"only copy", False)}


@pytest.mark.parametrize("task", ["../x", "a/b", "..", ""])
def test_a_task_id_cannot_lead_the_link_out_of_the_store(placed, tmp_path, task):
    """Defect class: a task ID with a path in it puts the link, or removes one, anywhere on the server."""
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(ValueError, match="task id"), worker._collected_artifacts(
            {"task_id": task}, placed.launch / "x.artifacts", placed.peer.root):
        pass
    assert sorted(tmp_path.rglob("*")) == before


def test_linked_files_count_once_in_the_disk_census(placed):
    """Defect class: the disk census follows the link and counts a running worker's files twice."""
    placed.source.parent.mkdir()
    state = Path(placed.host.data["state_root"])

    def used():
        walker = disk_census._Walker(dev=state.stat().st_dev, deadline=float("inf"), clock=lambda: 0.0)
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return walker.walk(fd, os.fstat(fd), 1)[0]
        finally:
            os.close(fd)

    with worker._collected_artifacts({"task_id": TASK}, placed.source, placed.peer.root):
        (placed.shared / "large").write_bytes(b"x" * (1 << 20))
        assert (placed.source / "large").is_file()
        linked = used()
    assert used() >= 1 << 20 and linked - used() < 64 << 10


@pytest.mark.parametrize("mutation", ["reason", "size"])
def test_kept_runs_report_recovers_after_settlement_updates_reason_or_size(refused, tmp_path, monkeypatch, mutation):
    """Defect class (#3170): placement settlement updating reason or size after Fleet commit breaks retry recovery."""
    import sys

    from lu_machinery.fleet_comms.authority import AuthorityService

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_dir.chmod(0o700)
    authority_root = tmp_path / "authority"
    with AuthorityService(root=authority_root) as service:
        service.create_channel("cto")
    sandbox_ctx = tmp_path / "sandbox-state.v1.json"
    sandbox_ctx.write_text(
        json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state_dir.resolve())}),
        encoding="utf-8",
    )
    sandbox_ctx.chmod(0o600)
    real_run = subprocess.run

    def isolated_run(command, **kwargs):
        assert command[0] == sys.executable
        assert command[1:4] == ["-I", "-m", "lu_machinery.fleet_comms"]
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": os.environ.get("HOME", str(tmp_path)),
            "LU_CONFIG_DIR": str(config_dir),
            "LU_HOST_CONTEXT": str(sandbox_ctx),
        }
        return real_run(
            [sys.executable, *command[1:], "--root", str(authority_root)],
            **{**kwargs, "cwd": state_dir, "env": env},
        )

    monkeypatch.setattr(cleanup.disk_watermark_alert.subprocess, "run", isolated_run)
    monkeypatch.setattr(cleanup.backup_failure_alert.subprocess, "run", isolated_run)
    monkeypatch.setattr(cleanup, "state_root", lambda: state_dir)
    monkeypatch.setattr(
        cleanup.disk_watermark_alert,
        "resolve_hygiene_owner",
        lambda _root: cleanup.disk_watermark_alert.OwnerRoute(
            recipient="claude-cto",
            active_hygiene_owner=False,
            reason="no_active_hygiene_lease",
        ),
    )

    row = json.loads(refused.journal.read_text(encoding="utf-8"))
    if mutation == "size":
        row.pop("bytes", None)
        refused.journal.write_text(json.dumps(row), encoding="utf-8")
    initial_reason = row["reason"]
    overdue_now = row["since"] + 86401.0

    real_write_json = pl._write_json
    write_attempts = 0

    def fail_first_sent_write(path, data, *args, **kwargs):
        nonlocal write_attempts
        if path == refused.journal and data.get("sent"):
            write_attempts += 1
            if write_attempts == 1:
                raise OSError("simulated failure before sent is persisted")
        return real_write_json(path, data, *args, **kwargs)

    monkeypatch.setattr(pl, "_write_json", fail_first_sent_write)
    first = cleanup.kept_runs_report(refused.tasks, apply=True, now=overdue_now)
    assert first["errors"] == 1 and first["count"] == 1
    assert not json.loads(refused.journal.read_text(encoding="utf-8")).get("sent")

    if mutation == "reason":
        with monkeypatch.context() as broken:
            broken.setattr(
                pl,
                "export_artifacts",
                Mock(side_effect=pl.HandsUnreachable("peer down")),
            )
            refused.settle()
        updated = json.loads(refused.journal.read_text(encoding="utf-8"))
        assert updated["reason"] == "placement_unreachable" and updated["reason"] != initial_reason
    else:
        with monkeypatch.context() as still_refused:
            still_refused.setattr(
                pl,
                "export_artifacts",
                Mock(side_effect=pl.PlacementError("placement_artifacts_invalid_file_count")),
            )
            refused.settle()
        updated = json.loads(refused.journal.read_text(encoding="utf-8"))
        assert isinstance(updated.get("bytes"), int) and updated["bytes"] > 0

    second = cleanup.kept_runs_report(refused.tasks, apply=True, now=overdue_now + 3600.0)
    assert second["errors"] == 0 and second["count"] == 1
    assert json.loads(refused.journal.read_text(encoding="utf-8"))["sent"] is True

    third = cleanup.kept_runs_report(refused.tasks, apply=True, now=overdue_now + 7200.0)
    assert third["errors"] == 0 and third["count"] == 1

    with AuthorityService(root=authority_root) as service:
        deliveries = service._conn.execute("SELECT message_id, recipient FROM authority_deliveries").fetchall()
        assert len(deliveries) == 1
        assert deliveries[0]["recipient"] == "claude-cto"


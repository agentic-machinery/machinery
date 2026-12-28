"""Regression tests for task scratch settlement: rendezvous census, Git-backed collected files and placed peer scratch (#1994, #3169, #3198)."""

from __future__ import annotations

import os
import resource
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.common import task_scratch
from lu_machinery.dispatcher import environment, hands_serve, placement, placement_base, scratch, store, worker
from lu_machinery.hygiene import tmp_sweep


def test_settlement_census_counts_agent_prefix_only_for_top_level_socket_dirs(monkeypatch, tmp_path):
    """Defect class (#1994): a finished task's scratch with pytest fixtures named ``ssh-keys`` or
    ``tmux-calls.log`` (or empty ``tmux-*``/``ssh-*`` directories) is counted as a live rendezvous and
    kept as ``in_use``.

    Control: a top-level ``tmux-1000`` or ``ssh-*`` directory holding a Unix socket, or a FIFO anywhere
    in the scratch, stays a rendezvous and keeps the scratch whole before and after the fix.
    """
    base = tmp_path / "var-tmp"
    base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)

    def settle(task_id: str, identity: dict, expected: str) -> dict:
        record = {"task_id": task_id, "status": "done", "task_scratch": identity}
        scratch.settle(record, lambda: True)
        assert record["task_scratch_disposition"] == expected, record
        return record

    # Control: top-level tmux-1000 and ssh-* directories holding a socket, and a FIFO, stay rendezvous.
    identity = scratch.create("control-task")
    tree = base / "control-task"
    (tree / "pytest-of-user").mkdir()
    (tree / "pytest-of-user" / "payload").write_bytes(b"p" * 4096)
    for agent_dir, sock_name in (("tmux-1000", "default"), ("ssh-XXXXabcd", "agent.1234")):
        sock_dir = tree / agent_dir
        sock_dir.mkdir()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with listener:
            monkeypatch.chdir(sock_dir)  # bind by relative name: tmp_path can exceed sun_path
            listener.bind(sock_name)
            listener.listen(1)
            monkeypatch.chdir(tmp_path)
            record = settle("control-task", identity, "in_use")
            assert scratch.pending(record)
            assert (sock_dir / sock_name).exists() and (tree / "pytest-of-user" / "payload").exists()
        shutil.rmtree(sock_dir)

    fifo = tree / "pytest-of-user" / "pipe"
    os.mkfifo(fifo)
    record = settle("control-task", identity, "in_use")
    assert scratch.pending(record) and fifo.exists()
    fifo.unlink()

    # Defect cases: pytest fixtures and empty directories with ssh-/tmux- prefixes are not rendezvous.
    (tree / "ssh-keys").write_text("fixture key\n")
    (tree / "pytest-of-user" / "tmux-calls.log").write_text("tmux call log\n")
    (tree / "pytest-of-user" / "ssh-keys").mkdir()
    (tree / "pytest-of-user" / "ssh-keys" / "id_ed25519").write_text("dummy\n")
    (tree / "tmux-1000").mkdir()
    (tree / "ssh-XXXXempty").mkdir()
    (tree / "ssh-XXXXempty" / "notes.txt").write_text("not a socket\n")

    record = settle("control-task", identity, "removed")
    assert not scratch.pending(record)
    assert not tree.exists()


def test_settlement_removes_a_scratch_whose_sockets_no_process_has_bound(monkeypatch, tmp_path):
    """Defect class (#3169): a socket file that an ended browser or Python process left behind keeps a finished
    task's whole scratch as ``in_use``, so gigabytes wait for the temp sweep and its seven-day quarantine.

    Control: while one of the sockets is still bound, listening or not, the scratch stays whole.
    """
    base = tmp_path / "var-tmp"
    base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    record = {"task_id": "dead-sockets", "status": "done", "task_scratch": scratch.create("dead-sockets")}
    tree = base / "dead-sockets"
    profile = tree / "com.google.Chrome.x" / "nested"
    profile.mkdir(parents=True)
    (tree / "payload").write_bytes(b"p" * 4096)
    monkeypatch.chdir(profile)  # bind by relative name: tmp_path can exceed sun_path
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as datagram,
    ):
        listener.bind("SingletonSocket")
        listener.listen(1)
        datagram.bind("notify")
        monkeypatch.chdir(tmp_path)
        scratch.settle(record, lambda: True)
        assert record["task_scratch_disposition"] == "in_use", record
        listener.close()
        scratch.settle(record, lambda: True)
        assert record["task_scratch_disposition"] == "in_use", record  # the datagram socket is still bound
        assert (tree / "payload").exists()

    assert (profile / "SingletonSocket").is_socket() and (profile / "notify").is_socket()
    scratch.settle(record, lambda: True)
    assert record["task_scratch_disposition"] == "removed", record
    assert not tree.exists()


def test_settlement_keeps_collected_files_until_somebody_moves_them(monkeypatch, tmp_path):
    """Defect class (#3169): settlement deletes audio or a book that a task collected and stored nowhere else.

    The scratch stays whole with a named reason and is asked again, so moving the files away releases it.
    """
    base = tmp_path / "var-tmp"
    base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    record = {"task_id": "collected", "status": "done", "task_scratch": scratch.create("collected")}
    tree = base / "collected"
    (tree / "src").mkdir()
    (tree / "src" / "book.pdf").write_bytes(b"p" * 4096)
    (tree / "log.txt").write_bytes(b"l" * 4096)

    scratch.settle(record, lambda: True)
    assert record["task_scratch_disposition"] == "retained" and scratch.pending(record), record
    assert "1 collected audio, PDF or e-book" in record["task_scratch_disposition_reason"]
    assert (tree / "src" / "book.pdf").is_file()
    assert not (tree / "log.txt").exists()

    (tree / "src" / "book.pdf").rename(tmp_path / "book.pdf")
    scratch.settle(record, lambda: True)
    assert record["task_scratch_disposition"] == "removed", record
    assert not tree.exists()


def _git(repo: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)


def _make_clone_with_audio(tmp_path: Path, name: str = "clone") -> tuple[Path, dict[str, bytes]]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    files = {
        "audio/lesson1.mp3": b"ID3-committed-audio-1-" + b"a" * 4096,
        "audio/lesson2.mp3": b"ID3-committed-audio-2-" + b"b" * 4096,
        "docs/guide.pdf": b"%PDF-1.7-committed-" + b"c" * 4096,
        "content/lesson.md": b"# Lesson 1\nHello\n",
    }
    for rel, data in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, files


def _setup_scratch_base(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    base = tmp_path / "var-tmp"
    base.mkdir()
    monkeypatch.setattr(environment, "TASK_SCRATCH_BASE", base)
    monkeypatch.setattr(environment, "TASK_SCRATCH_PATH_MAX", 4096)
    return base


def test_ac03_recording_not_in_git_stays_while_regenerable_goes(monkeypatch, tmp_path):
    """Defect class (#3198 AC-01, AC-03): a recording not in Git stays at its path while regenerable files go."""
    base = _setup_scratch_base(monkeypatch, tmp_path)
    clone, _ = _make_clone_with_audio(tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [clone])

    record = {"task_id": "rec-only", "status": "done", "task_scratch": scratch.create("rec-only")}
    tree = base / "rec-only"
    recording = tree / "recordings" / "unique.mp3"
    recording.parent.mkdir(parents=True)
    recording_bytes = b"ID3-not-in-git-" + b"u" * 4096
    recording.write_bytes(recording_bytes)
    (tree / "build.log").write_bytes(b"log" * 2048)
    (tree / "dist").mkdir()
    (tree / "dist" / "index.html").write_bytes(b"<html></html>" * 200)

    scratch.settle(record, lambda: True)

    assert record["task_scratch_disposition"] == "retained", record
    assert scratch.pending(record)
    assert "1 collected audio, PDF or e-book" in record["task_scratch_disposition_reason"]
    assert recording.is_file() and recording.read_bytes() == recording_bytes
    assert not (tree / "build.log").exists()
    assert not (tree / "dist").exists()
    # Also verify an unreadable collected file inside scratch (unknown content) stays untouched.
    locked = tree / "recordings" / "locked.mp3"
    locked.write_bytes(b"ID3-locked-" + b"x" * 4096)
    os.chmod(locked, 0o000)
    try:
        scratch.settle(record, lambda: True)
        assert record["task_scratch_disposition"] == "retained", record
        assert locked.is_file() and recording.is_file()
    finally:
        os.chmod(locked, 0o600)


def test_ac03_recording_beside_full_export_stays_and_export_goes(monkeypatch, tmp_path):
    """Defect class (#3198 AC-01, AC-03): a full Git export beside a unique recording stayed whole because the
    export held committed audio files. The export (committed audio included) must go while the unique recording stays.
    """
    base = _setup_scratch_base(monkeypatch, tmp_path)
    clone, committed = _make_clone_with_audio(tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [clone])

    record = {"task_id": "export-and-rec", "status": "done", "task_scratch": scratch.create("export-and-rec")}
    tree = base / "export-and-rec"
    export_dir = tree / "export"
    for rel, data in committed.items():
        target = export_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (tree / "site-dist" / "audio").mkdir(parents=True)
    (tree / "site-dist" / "audio" / "copy.mp3").write_bytes(committed["audio/lesson1.mp3"])
    unique = tree / "export" / "audio" / "field-recording.wav"
    unique_bytes = b"RIFF-unique-recording-" + b"z" * 4096
    unique.write_bytes(unique_bytes)

    scratch.settle(record, lambda: True)

    assert record["task_scratch_disposition"] == "retained", record
    assert scratch.pending(record)
    assert unique.is_file() and unique.read_bytes() == unique_bytes
    # Committed export files (including audio and PDFs) and site build went.
    assert not (export_dir / "audio" / "lesson1.mp3").exists()
    assert not (export_dir / "audio" / "lesson2.mp3").exists()
    assert not (export_dir / "docs" / "guide.pdf").exists()
    assert not (export_dir / "content" / "lesson.md").exists()
    assert not (tree / "site-dist").exists()

    # Once the unique recording is moved out, the next pass removes the folder completely.
    unique.rename(tmp_path / "saved.wav")
    scratch.settle(record, lambda: True)
    assert record["task_scratch_disposition"] == "removed", record
    assert not scratch.pending(record)
    assert not tree.exists()


def test_ac03_export_all_in_git_removes_whole_folder_and_tmp_sweep_clears(monkeypatch, tmp_path):
    """Defect class (#3198 AC-01): a folder whose collected files are all proven in Git stayed whole."""
    base = _setup_scratch_base(monkeypatch, tmp_path)
    clone, committed = _make_clone_with_audio(tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [clone])

    record = {"task_id": "export-only", "status": "done", "task_scratch": scratch.create("export-only")}
    tree = base / "export-only"
    for rel, data in committed.items():
        target = tree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    assert tmp_sweep.collected_files(tree) == 0
    scratch.settle(record, lambda: True)
    assert record["task_scratch_disposition"] == "removed", record
    assert not tree.exists()


def test_ac03_running_process_socket_mount_and_changed_identity_keep_everything(monkeypatch, tmp_path):
    """Defect class (#3198 AC-03): partial pruning must never delete anything when a running process, a bound
    socket, a mount point, or a changed folder identity holds the scratch.
    """
    base = _setup_scratch_base(monkeypatch, tmp_path)
    clone, committed = _make_clone_with_audio(tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [clone])

    def populate(task_id: str) -> tuple[dict, Path, Path, Path]:
        identity = scratch.create(task_id)
        tree = base / task_id
        disposable = tree / "export" / "audio" / "lesson1.mp3"
        disposable.parent.mkdir(parents=True)
        disposable.write_bytes(committed["audio/lesson1.mp3"])
        unique = tree / "unique.mp3"
        unique.write_bytes(b"ID3-keep-" + b"k" * 4096)
        return {"task_id": task_id, "status": "done", "task_scratch": identity}, tree, disposable, unique

    # 1. Running process holding an open file inside the scratch keeps everything.
    rec_proc, _tree_proc, disp_proc, uniq_proc = populate("guard-proc")
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; f=open(sys.argv[1]); print('ready', flush=True); time.sleep(60)", str(disp_proc)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        scratch.settle(rec_proc, lambda: True)
        assert rec_proc["task_scratch_disposition"] == "in_use", rec_proc
        assert disp_proc.is_file() and uniq_proc.is_file()
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # 2. Bound socket inside the scratch keeps everything.
    rec_sock, tree_sock, disp_sock, uniq_sock = populate("guard-sock")
    sock_dir = tree_sock / "sock"
    sock_dir.mkdir()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        monkeypatch.chdir(sock_dir)
        listener.bind("live.sock")
        listener.listen(1)
        monkeypatch.chdir(tmp_path)
        scratch.settle(rec_sock, lambda: True)
        assert rec_sock["task_scratch_disposition"] == "in_use", rec_sock
        assert disp_sock.is_file() and uniq_sock.is_file()

    # 3. Mount point below the scratch keeps everything.
    rec_mnt, tree_mnt, disp_mnt, uniq_mnt = populate("guard-mount")
    mnt_sub = tree_mnt / "mounted"
    mnt_sub.mkdir()
    real_mounts = task_scratch.mount_points()
    assert real_mounts is not None
    monkeypatch.setattr(task_scratch, "mount_points", lambda: real_mounts | {str(mnt_sub.resolve())})
    scratch.settle(rec_mnt, lambda: True)
    monkeypatch.setattr(task_scratch, "mount_points", lambda: real_mounts)
    assert rec_mnt["task_scratch_disposition"] == "refused", rec_mnt
    assert disp_mnt.is_file() and uniq_mnt.is_file()

    # 4. Changed folder identity (swapped directory inode) keeps everything.
    rec_id, tree_id, _disp_id, _uniq_id = populate("guard-ident")
    other = base / "guard-ident-other"
    tree_id.rename(other)
    tree_id.mkdir(mode=0o700)
    swapped_file = tree_id / "disposable.txt"
    swapped_file.write_text("do not touch\n")
    scratch.settle(rec_id, lambda: True)
    assert rec_id["task_scratch_disposition"] == "refused", rec_id
    assert swapped_file.is_file()


def test_ac03_unreadable_clone_keeps_collected_files(monkeypatch, tmp_path):
    """Defect class (#3198 AC-03): when a local clone cannot be read, collected files are not proven in Git and stay."""
    base = _setup_scratch_base(monkeypatch, tmp_path)
    clone, committed = _make_clone_with_audio(tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [clone])

    # Control: while readable, committed audio is proven in Git (0 unbacked).
    control = tmp_path / "control"
    control.mkdir()
    (control / "lesson1.mp3").write_bytes(committed["audio/lesson1.mp3"])
    assert tmp_sweep.collected_files(control) == 0

    record = {"task_id": "unreadable-clone", "status": "done", "task_scratch": scratch.create("unreadable-clone")}
    tree = base / "unreadable-clone"
    audio = tree / "export" / "audio" / "lesson1.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(committed["audio/lesson1.mp3"])
    (tree / "export" / "notes.txt").write_text("regenerable\n")

    git_objects = clone / ".git" / "objects"
    old_mode = git_objects.stat().st_mode & 0o777
    os.chmod(git_objects, 0o000)
    try:
        assert tmp_sweep.collected_files(tree) == 1
        scratch.settle(record, lambda: True)
        assert record["task_scratch_disposition"] == "retained", record
        assert audio.is_file() and audio.read_bytes() == committed["audio/lesson1.mp3"]
        assert not (tree / "export" / "notes.txt").exists()
    finally:
        os.chmod(git_objects, old_mode)

    # Once readable again, the next pass proves the audio in Git and removes the folder.
    scratch.settle(record, lambda: True)
    assert record["task_scratch_disposition"] == "removed", record
    assert not tree.exists()


def test_ac04_thirty_thousand_files_under_20s_and_skips_node_modules(monkeypatch, tmp_path):
    """Defect class (#3198 AC-04): checking a 30,000-file folder takes over 20s or hashes files inside node_modules."""
    clone, committed = _make_clone_with_audio(tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [clone])

    folder = tmp_path / "big-export"
    folder.mkdir()
    # 20,000 regular files across 200 directories + 10,000 files inside node_modules (including large .mp3 files).
    for d in range(200):
        sub = folder / "export" / f"d{d:03d}"
        sub.mkdir(parents=True)
        for i in range(100):
            (sub / f"f{i:03d}.txt").write_bytes(b"x")
    nm = folder / "site" / "node_modules"
    for d in range(100):
        sub = nm / f"pkg{d:03d}"
        sub.mkdir(parents=True)
        (sub / "sample.mp3").write_bytes(b"ID3-pkg-audio-" + b"n" * 4096)
        for i in range(99):
            (sub / f"m{i:03d}.js").write_bytes(b"y")
    # Add committed audio files in the export plus one unique recording.
    (folder / "export" / "lesson1.mp3").write_bytes(committed["audio/lesson1.mp3"])
    (folder / "export" / "unique.mp3").write_bytes(b"ID3-unique-" + b"q" * 4096)

    hashed_names: list[str] = []
    real_hasher = tmp_sweep._git_blob_sha1_fd

    def spy_hasher(dir_fd: int, name: str, expected_dev: int) -> str | None:
        resolved_dir = os.readlink(f"/proc/self/fd/{dir_fd}")
        hashed_names.append(os.path.join(resolved_dir, name))
        return real_hasher(dir_fd, name, expected_dev)

    monkeypatch.setattr(tmp_sweep, "_git_blob_sha1_fd", spy_hasher)

    t0 = time.monotonic()
    unbacked = tmp_sweep.unbacked_collected_files(folder)
    elapsed = time.monotonic() - t0

    assert elapsed < 20.0, f"30,000-file check took {elapsed:.2f}s (>= 20s)"
    assert unbacked == [("export", "unique.mp3")]
    assert not any("node_modules" in p for p in hashed_names), hashed_names
    assert len(hashed_names) == 2  # only the two non-build collected files were hashed


def test_ac02_placed_write_scratch_settled_on_peer_and_retries_after_lost_connection(monkeypatch, tmp_path):
    """Defect class (#3198 AC-02): a placed write run recorded absent on main while its scratch stayed on the peer.

    Settlement must run on the peer by the same rule only after the peer process is proven gone and declared
    artifacts are taken over, record real outcome and bytes on main, and retry on lost connection without ever
    reporting removed.
    """
    peer_scratch_base = _setup_scratch_base(monkeypatch, tmp_path)
    clone, committed = _make_clone_with_audio(tmp_path, name="peer-clone")

    peer_state = tmp_path / "peer-state"
    peer_state.mkdir(mode=0o700)
    settings = hands_serve.ServeSettings(
        server="server2",
        state_root=peer_state,
        wheel_sha256="a" * 64,
        repositories={"https://example.invalid/repo.git": clone},
    )
    host = hands_serve.Host(settings, tmp_path / "hands.json")

    task_id = "placed-write-1"
    nonce = "1111222233334444"
    h = placement_base.run_hash(task_id, nonce)

    # Simulate peer run directory with launch 1 and a scratch created by run_placed_provider.
    run_dir = host.run_dir(h)
    launch_out = host.launch_dir(h, 1) / "out"
    task_dir = launch_out / ".task"
    task_dir.mkdir(parents=True)
    placement_base._write_json(run_dir / "run.json", {"task_id": task_id, "nonce": nonce, "origin_url": "https://example.invalid/repo.git"}, root=peer_state)

    peer_record = {"task_id": task_id, "run_nonce": nonce, "status": "running", "mode": "workspace-write"}
    scratch.start(peer_record, task_id)
    placement_base._write_json(task_dir / "task.json", peer_record, root=peer_state)

    tree = peer_scratch_base / task_id
    (tree / "export" / "audio").mkdir(parents=True)
    (tree / "export" / "audio" / "lesson1.mp3").write_bytes(committed["audio/lesson1.mp3"])
    (tree / "export" / "big.bin").write_bytes(b"x" * 65536)

    # Wire main-side task store and placement sidecar.
    main_tasks = tmp_path / "main-tasks"
    main_tasks.mkdir()
    monkeypatch.setattr(store, "tasks_dir", lambda: main_tasks)
    pstate_dir = placement.state_directory(main_tasks)
    pstate_dir.mkdir(parents=True)
    sidecar_path = placement.PlacementRun.record_path(pstate_dir, task_id, nonce)

    class PeerBridge:
        server = "server2"
        reachable = True
        drop_after_peer = False

        def get(self, hh: str, n: int, name: str, offset: int, limit: int, *, timeout: float) -> bytes:
            if not self.reachable:
                raise placement.HandsUnreachable("get")
            _, data = host.get(hh, n, name, offset, limit)
            if self.drop_after_peer:
                self.drop_after_peer = False
                raise placement.HandsReplyLost("get")
            return data

    bridge = PeerBridge()
    main_record_path = main_tasks / f"{task_id}.json"
    main_record = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": nonce,
        "status": "done",
        "mode": "workspace-write",
        "server": "server2",
        "placement": {"server": "server2"},
    }
    store.replace(main_record, main_record_path)

    def write_sidecar(artifacts_state: str) -> placement.PlacementRun:
        placement_base._write_json(
            sidecar_path,
            {
                "task_id": task_id,
                "nonce": nonce,
                "h": h,
                "server": "server2",
                "mode": "workspace-write",
                "status": "done",
                "committed": True,
                "current_launch": 1,
                "launches": {"1": {"state": "sealed"}},
                "artifacts": {"state": artifacts_state},
            },
            root=pstate_dir,
        )
        return placement.PlacementRun(sidecar_path, bridge, placement.PlacementSettings(), result_root=main_tasks)  # type: ignore[arg-type]

    # 1. While declared artifacts are NOT taken over ("kept"), peer scratch is NOT settled or deleted.
    placed_run = write_sidecar("kept")
    monkeypatch.setattr(host, "_launch_busy", lambda _h, _n: False)
    worker._settle_placed_task_scratch(main_record_path, main_record, placed_run)
    assert main_record["task_scratch_disposition"] == "retained", main_record
    assert tree.is_dir() and (tree / "export" / "big.bin").is_file()

    # 2. Artifacts promoted, but peer process is still running -> peer refuses to delete, keeps everything.
    placed_run = write_sidecar("promoted")
    monkeypatch.setattr(host, "_launch_busy", lambda _h, _n: True)
    worker._settle_placed_task_scratch(main_record_path, main_record, placed_run)
    assert main_record["task_scratch_disposition"] == "retained", main_record
    assert "not proven gone" in main_record["task_scratch_disposition_reason"]
    assert tree.is_dir() and (tree / "export" / "big.bin").is_file()

    # 3. Process gone, artifacts promoted, but connection unreachable -> retained (never removed!), folder stays.
    monkeypatch.setattr(host, "_launch_busy", lambda _h, _n: False)
    bridge.reachable = False
    worker._settle_placed_task_scratch(main_record_path, main_record, placed_run)
    assert main_record["task_scratch_disposition"] == "retained", main_record
    assert scratch.pending(main_record)
    assert tree.is_dir()

    # 4. Connection returns, peer releases run (moving identity to tombstone!), then reply drops AFTER peer deletes!
    bridge.reachable = True
    host.release(h)
    assert not host.run_dir(h).exists()
    bridge.drop_after_peer = True
    worker._settle_placed_task_scratch(main_record_path, main_record, placed_run)
    assert main_record["task_scratch_disposition"] == "retained", main_record  # lost reply NEVER reports removed
    assert not tree.exists()  # peer actually deleted it

    # 5. Next retry via settle_left_worktrees (hourly pass) gets the cached real outcome & bytes from the peer tombstone!
    monkeypatch.setattr(
        placement.PlacementConfiguration,
        "load",
        classmethod(lambda cls, *_a, **_k: SimpleNamespace(hands=lambda _s: bridge, settings=placement.PlacementSettings())),
    )
    worker.settle_left_worktrees(salvage=False)
    persisted = store.read(task_id, nonce)
    assert persisted is not None
    assert persisted["task_scratch_disposition"] == "removed", persisted
    assert persisted["task_scratch_bytes"] >= 65536
    assert not scratch.pending(persisted)

    # 6. Peer-side unbacked recording beside an export keeps ONLY the recording on the peer and records retained + bytes.
    task2 = "placed-write-2"
    nonce2 = "5555666677778888"
    h2 = placement_base.run_hash(task2, nonce2)
    run2 = host.run_dir(h2)
    task2_dir = host.launch_dir(h2, 1) / "out" / ".task"
    task2_dir.mkdir(parents=True)
    placement_base._write_json(run2 / "run.json", {"task_id": task2, "nonce": nonce2, "origin_url": "https://example.invalid/repo.git"}, root=peer_state)
    peer_rec2 = {"task_id": task2, "run_nonce": nonce2, "status": "running", "mode": "workspace-write"}
    scratch.start(peer_rec2, task2)
    placement_base._write_json(task2_dir / "task.json", peer_rec2, root=peer_state)
    tree2 = peer_scratch_base / task2
    (tree2 / "export" / "audio").mkdir(parents=True)
    (tree2 / "export" / "audio" / "lesson1.mp3").write_bytes(committed["audio/lesson1.mp3"])
    (tree2 / "export" / "big.bin").write_bytes(b"y" * 65536)
    rec2_file = tree2 / "export" / "audio" / "new-take.mp3"
    rec2_bytes = b"ID3-peer-unique-" + b"w" * 4096
    rec2_file.write_bytes(rec2_bytes)
    main_rec2_path = main_tasks / f"{task2}.json"
    main_rec2 = {
        "schema_version": 2,
        "task_id": task2,
        "run_nonce": nonce2,
        "status": "done",
        "mode": "workspace-write",
        "server": "server2",
        "placement": {"server": "server2"},
    }
    store.replace(main_rec2, main_rec2_path)
    sidecar2 = placement.PlacementRun.record_path(pstate_dir, task2, nonce2)
    placement_base._write_json(
        sidecar2,
        {
            "task_id": task2,
            "nonce": nonce2,
            "h": h2,
            "server": "server2",
            "mode": "workspace-write",
            "status": "done",
            "committed": True,
            "current_launch": 1,
            "launches": {"1": {"state": "sealed"}},
            "artifacts": {"state": "none"},
        },
        root=pstate_dir,
    )
    host.release(h2)
    worker.settle_left_worktrees(salvage=False)
    persisted2 = store.read(task2, nonce2)
    assert persisted2 is not None
    assert persisted2["task_scratch_disposition"] == "retained", persisted2
    assert "1 collected audio, PDF or e-book" in persisted2["task_scratch_disposition_reason"]
    assert 0 < persisted2["task_scratch_bytes"] < 65536
    assert rec2_file.is_file() and rec2_file.read_bytes() == rec2_bytes
    assert not (tree2 / "export" / "big.bin").exists()
    assert not (tree2 / "export" / "audio" / "lesson1.mp3").exists()

    # Once moved off the peer, the next hourly pass deletes the remaining folder and records removed.
    rec2_file.unlink()
    worker.settle_left_worktrees(salvage=False)
    persisted2_after = store.read(task2, nonce2)
    assert persisted2_after is not None
    assert persisted2_after["task_scratch_disposition"] == "removed", persisted2_after
    assert not tree2.exists()


def test_wide_sibling_directories_do_not_exhaust_or_leak_file_descriptors(monkeypatch, tmp_path):
    """Defect class (#3198 F1-scan-fd-exhaustion): opening every sibling directory simultaneously exhausts
    RLIMIT_NOFILE on wide scratch folders and leaks pending descriptors on error, breaking later settlements.
    """
    base = _setup_scratch_base(monkeypatch, tmp_path)
    monkeypatch.setattr(tmp_sweep, "local_git_clones", lambda: [])

    record = {"task_id": "wide-dir", "status": "done", "task_scratch": scratch.create("wide-dir")}
    tree = base / "wide-dir"
    # More sibling directories than the lowered soft RLIMIT_NOFILE below.
    for i in range(600):
        sub = tree / f"dir_{i:04d}"
        sub.mkdir()
        (sub / "note.txt").write_bytes(b"x")

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = min(soft, 256)
    fds_before = len(os.listdir("/proc/self/fd"))
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        scratch.settle(record, lambda: True)
        assert record["task_scratch_disposition"] == "removed", record
        assert not tree.exists()
        assert len(os.listdir("/proc/self/fd")) == fds_before

        # Also verify an error mid-scan closes every ancestor descriptor and leaks nothing.
        err_tree = tmp_path / "err-tree"
        (err_tree / "a" / "b").mkdir(parents=True)
        (err_tree / "a" / "c").mkdir(parents=True)
        os.chmod(err_tree / "a" / "b", 0o000)
        try:
            with pytest.raises(PermissionError):
                tmp_sweep.unbacked_collected_files(err_tree)
            assert len(os.listdir("/proc/self/fd")) == fds_before
        finally:
            os.chmod(err_tree / "a" / "b", 0o700)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

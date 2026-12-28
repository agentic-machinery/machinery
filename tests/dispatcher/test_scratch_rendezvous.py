"""Regression test for task scratch settlement rendezvous census (#1994)."""

from __future__ import annotations

import os
import shutil
import socket

from lu_machinery.dispatcher import environment, scratch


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
